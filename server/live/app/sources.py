"""A namespace admin's registration of a live source: add, rotate, remove and list, and
its spec: set it for approval, and approve it by digest.

An add or a rotate runs the engine's checklist on what it would store before it takes the
namespace's claim, and stores nothing when a check fails, so a failed rotate keeps the
working credential. A re-add merges first: every field the caller left out keeps its
stored value, and a field still unset takes the engine's default. A re-add without the
credential may change what the source reads, never where or as whom it connects, so a
stored credential never reaches a host it was not sent for. An `obo` source holds the key
its grants are signed with, which no caller sends: a re-add may move it, and it gets a new
key when it moves to another upstream (`checklist.upstream`). On the same upstream a
re-add keeps the key, and refuses when the key does not open: only a remove and an add
make a new one.

A spec is checked and stored pending under its digest, and the answer says what
approving that digest would change, the outbound hosts it would let the org's live calls
reach among them. An approval takes the digest, never the text: it reads the pending rows
back, refuses them unless they still give the digest, runs the golden check, which vets
every host of the source first, on the target before it takes the namespace's claim, and
then activates the spec, raises the registration's generation and lists its hosts for the
org's live calls. A registration is ready only once every check, the golden one included,
passes.

The handlers name no engine: the engine's adapter (`server.live.app.engines`) says which
fields and credential modes it takes, whether it seals a secret, how it checks a
candidate and how it parses and proves a spec.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from server.auth import authz, machines
from server.auth.context import current_auth, principal_of
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import signed_in_subject
from server.core import environment_tier
from server.core.background import gather_or_cancel
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc, naive_utc_now_ms, utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    NotFoundError,
    ValidationError,
)
from server.core.listed_names import quoted_name, quoted_scope
from server.core.secrets_at_rest import resealed, seal, under_target, unseal
from server.core.ttl_cache import TtlCache
from server.knowledge.api.models_catalog import KnowledgeSourceRate
from server.knowledge.domain.catalogue_declaration import readable
from server.knowledge.domain.entity_catalog import ENTITY_CATALOG_MIGRATION, CatalogState
from server.live.api.models_catalogues import LiveCatalogueState
from server.live.api.models_sources import (
    RESERVED_NAMES,
    LiveOperationCard,
    LivePendingSpec,
    LiveSourceAddInput,
    LiveSourceApproveInput,
    LiveSourceCheckInput,
    LiveSourceListInput,
    LiveSourceListOutput,
    LiveSourceRemoveInput,
    LiveSourceRemoveOutput,
    LiveSourceRotateInput,
    LiveSourceRow,
    LiveSourceSetSpecInput,
    LiveSourceSetSpecOutput,
    LiveSpecDiff,
)
from server.live.app import (
    broker,
    cards,
    catalogues,
    checklist,
    egress_hosts,
    engines,
    notices,
    registration_tiers,
    registrations,
)
from server.live.app.checklist import Candidate
from server.live.app.engines import EngineAdapter, SpecCheck, SpecParser
from server.live.app.reach import LiveReach
from server.live.domain import cards as schema_cards
from server.live.domain import checks, hop_grant, mapped, schema_text, spec
from server.live.domain.checks import CheckResult
from server.live.domain.model import SYSTEM_ACTOR, Limits, SourceRow, Spec, instant, op_mode
from server.live.store import sources
from server.live.store import specs as spec_store
from server.live.store.sources import CREDENTIAL_PURPOSE
from server.live.store.specs import ActiveOp
from server.memory.app.provenance import acting_actor, writer_actor
from server.memory.domain.entity_kinds import EntitySpec
from server.memory.domain.provenance import source_class_for
from server.observability import degradations, metrics
from server.operations import read_projection
from server.operations.base import Role
from server.settings import settings

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

log = logging.getLogger(__name__)

# The bound of one checklist run as a whole (an add's, a rotate's, a check's), below the
# ops' `client_timeout_s`, so a client never gives up while the server goes on, and the
# re-check worker sizes its claim from it.
# not a setting: tied to the ops' declared client timeout
CHECKLIST_S: Final = 40.0
# The bound of one approval's golden check, below the approve op's `client_timeout_s`.
# not a setting: tied to the op's declared client timeout
APPROVE_CHECK_S: Final = 60.0
# The refusing findings a spec refusal lists at most.
# not a setting: the refusal's wire size is bounded by it
_FINDINGS_MAX: Final = 20
# The `reason` of every add refusal that asks for the credential.
CREDENTIAL_REQUIRED: Final = "credential_required"
# Why a re-check judged nothing: cut at `CHECKLIST_S`, or its login refused at the login's
# connection limit with no connection of this process to borrow. Each is the metric's
# `reason` too.
_CUT: Final = "timeout"
_BUSY: Final = "connections_in_use"
# The `engine_json` key of an `obo` source's public key: set by the server, never an
# engine option, so no add input carries it and an Edit never sends it back.
PUBLIC_KEY_FIELD: Final = "hop_grant_public_key"
_OTHER_ENGINE = "remove this source first to register another engine under its name"
_CHANGED = "the source changed while it was checked; nothing was stored; send it again"
_CHANGED_UNDER_CHECK = "the source changed while it was checked; nothing was stored; check it again"
_OBO_NEW_KEY = (
    "remove the source and add it again for a new key, then pin its new public key and its "
    "new audience (urn:loom:live:<source_id>) upstream"
)
_OBO_ROTATE = (
    "an obo source holds the key its grants are signed with, not a credential: " + _OBO_NEW_KEY
)
_OBO_KEY_UNOPENED = "the stored key cannot be opened; nothing was stored; " + _OBO_NEW_KEY
_OBO_CREDENTIAL = (
    "an obo source takes no credential: Loom makes the key its grants are signed with; "
    "leave credential out"
)


def audit_subject(input: Any, response: Mapping[str, Any]) -> dict[str, Any]:
    """What an audit row of a registration change records: never the credential or the
    login. `response` is the answer as the transport dumped it. An add or a rotate records
    the ad hoc switch it stored (`ad_hoc_sql`: 0 off, else the role that turned it on),
    whether the caller sent one or not, which the answer shows only as whether it serves.
    An add records the tier it stored, its check and the override it granted, whose
    reason the audit log holds as a digest (`registration_tiers.audit`)."""
    out: dict[str, Any] = {"org": input.org, "namespace": input.namespace, "name": input.name}
    for f in ("source_id", "engine", "generation", "check_state"):
        if (value := response.get(f)) is not None:
            out[f] = value
    if (stored := getattr(input, "_ad_hoc_stored", None)) is not None:
        out["ad_hoc_sql"] = stored
    return out | getattr(input, "_tier_audit", {})


def remove_audit_subject(
    input: LiveSourceRemoveInput, response: Mapping[str, Any]
) -> dict[str, Any]:
    """What an audit row of a removal records: the source, whether it was there (`removed`),
    whether the call only said what it would remove (`dry_run`), how many approved
    operations the source held, and how many schema cards under its name the call retired
    from search and kept (`cards_retired`, `cards_kept`): an applied remove of a name no
    source holds retires them too. The name is an identifier the input bounds to a
    name's shape, which the ledger row of the call holds as written, so the row names it
    whatever the call found. `response` is the answer as the transport dumped it."""
    out: dict[str, Any] = {"org": input.org, "namespace": input.namespace, "name": input.name}
    for f in ("removed", "dry_run", "operations", "cards_retired", "cards_kept"):
        out[f] = response.get(f)
    return out


# ---- ad hoc SQL: the deployment's switch, and each source's, stored as the role of the
# act that turned it on, so raising the approval role turns off every switch a lower role
# turned on without rewriting a row


_ORG_ADMIN_ONLY = "Only an org admin may turn on ad hoc SQL for a live source here."


def _required() -> int:
    """The role a source's stored switch must hold to serve: live_sql_approval_role."""
    return int(Role.ORG_ADMIN if settings.live_sql_approval_role == "org_admin" else Role.ADMIN)


def _org_admin(auth: AuthInfo | None, org: str) -> bool:
    # With auth off every caller holds every role.
    return auth is None or authz.org_wide_admin(auth, org)


def _approver(auth: AuthInfo | None, org: str) -> bool:
    """Whether the caller holds live_sql_approval_role; every caller of an add or a rotate
    is an admin."""
    return settings.live_sql_approval_role != "org_admin" or _org_admin(auth, org)


def _ad_hoc_value(auth: AuthInfo | None, org: str, wanted: bool | None, stored: int) -> int:
    """The stored switch after an add that sent `wanted` (None: left out) over `stored`:
    left out keeps it, false turns it off, and true keeps a switch already on at the
    required role, else stores the caller's role. Refused when the caller does not hold
    the approval role."""
    if wanted is None:
        return stored
    if not wanted:
        return 0
    if stored >= _required():
        return stored
    if not _approver(auth, org):
        raise AuthInsufficientError(_ORG_ADMIN_ONLY)
    return int(Role.ORG_ADMIN if _org_admin(auth, org) else Role.ADMIN)


def _ad_hoc_switch(
    auth: AuthInfo | None, org: str, wanted: bool | None, live: SourceRow | None, *, moved: bool
) -> tuple[int, str]:
    """(the stored switch, who turned it on) an add or a rotate writes: a kept switch keeps
    who turned it on, a changed one names the caller, and one off names nobody. A switch
    follows a target that moved only for a caller who holds the approval role, as the
    spec waits for approval there again."""
    stored = live.ad_hoc_sql if live is not None and (not moved or _approver(auth, org)) else 0
    value = _ad_hoc_value(auth, org, wanted, stored)
    if value == stored:
        return value, live.ad_hoc_sql_by if live is not None and value else ""
    return value, writer_actor("explicit") if value else ""


def ad_hoc_allowed(row: SourceRow) -> bool:
    """Whether the source runs ad hoc SQL now: the deployment's switch is on and the
    source's is on at the required role."""
    return settings.live_sql_enabled and row.ad_hoc_sql >= _required()


def ad_hoc_off(auth: AuthInfo | None, org: str) -> Literal["deployment", "role"] | None:
    """Why the caller cannot turn a source's switch on; None when it can."""
    if not settings.live_sql_enabled:
        return "deployment"
    return None if _approver(auth, org) else "role"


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
        "required_filters": head.required_filters,
        **a.option_fields_of(head.engine_json),
    }
    return {f: v for f, v in stored.items() if f not in a.refused}


def view(
    row: SourceRow, *, admin: bool, operations: Sequence[LiveOperationCard] = ()
) -> LiveSourceRow:
    """The row a caller is shown: whether it serves, whether it runs ad hoc SQL, its tier
    check and the approved `operations` it is shown for every reader; connection details,
    checks, the ad hoc switch's stored state and a tier override's reason for a namespace
    admin only."""
    serving, expires = registrations.serving_state(row, utc_now())
    tier, tier_check = registration_tiers.view(row, admin=admin)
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
        "operations": list(operations),
        "ad_hoc_sql": ad_hoc_allowed(row),
        "tier": tier,
        "tier_check": tier_check,
    }
    if admin:
        a = engines.adapter(row.engine)
        out |= {
            "ad_hoc_sql_stored": row.ad_hoc_sql >= _required(),
            "ad_hoc_sql_off": ad_hoc_off(current_auth(), row.org),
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
            "required_filters": row.required_filters,
            **(a.option_fields_of(row.engine_json) if a is not None else {}),
        }
        if engines.holds_signing_key(row.engine, row.credential_mode):
            out |= {
                "hop_grant_public_key": json.loads(row.engine_json or "{}").get(PUBLIC_KEY_FIELD),
                "hop_grant_issuer": hop_grant.issuer(),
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
    with nothing stored, and a passing run that judged no login, on a pooled connection
    (`checks.judged`), answers `ConnectionsInUse`."""
    try:
        async with asyncio.timeout(CHECKLIST_S):
            found, version, objects_json = await a.checklist(
                candidate, secret, principal=principal_of(current_auth())
            )
    except TimeoutError:
        raise ValidationError(
            f"the checklist did not finish within {CHECKLIST_S:.0f} seconds; nothing was stored",
            reason="check_timeout",
        ) from None
    results, unjudged = checks.judged(found)
    if any(not r.ok for r in results):
        raise ValidationError(
            checks.refusal_text(results),
            reason="checklist",
            checks=checks.items_of(results, login=candidate.login),
        )
    if unjudged:
        # No new login proved the credential: nothing is stored on a pooled connection's word.
        raise checklist.ConnectionsInUse()
    return results, version, objects_json


def _moved(a: EngineAdapter, candidate: Candidate, head: SourceRow) -> bool:
    """Whether `candidate` connects to another target than `head`: another credential
    mode, host, port, TLS, login or replica hosts, another database where the engine logs
    in to one (`EngineAdapter.database_moves`), or another of what the engine's options
    send the secret to (`EngineAdapter.target_of`), such as a PromQL source's tenant."""
    if a.database_moves and candidate.database != head.database:
        return True
    moved = checklist.target(candidate) != checklist.target(head)
    return moved or a.target_of(candidate.engine_json) != a.target_of(head.engine_json)


def _kept_golden(head: SourceRow, results: list[CheckResult], *, moved: bool) -> list[CheckResult]:
    """`results` with the head's golden check kept when the target did not move: the
    golden check never ran on another target."""
    if moved:
        return results
    golden = [
        r for r in checks.results_of(head.check_items, engine=head.engine) if r.code == "golden"
    ]
    return checks.merge(golden, results)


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
    engine's default for a field still unset. A sent field goes in as the input holds it:
    its nested models were validated with the body and pass as they are, where their dump
    would be validated again."""
    merged = {
        **(input_of(old, a) if old is not None else {}),
        **{f: getattr(input, f) for f in sent - {"engine"}},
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
    engine does not take it or this deployment cannot serve it (`EngineAdapter.admits`).
    `sent`: the fields the caller wrote, before the merge."""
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
    candidate = Candidate(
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
    if a.admits is not None:
        a.admits(candidate)
    return candidate


def _secret(input: LiveSourceAddInput, old: SourceRow | None, needed: bool, *, moved: bool) -> str:
    """The secret the checklist logs in with: the one sent, or a live head's stored one for
    a re-add to the same target (`moved` False)."""
    if not needed:
        return ""
    if input.credential is not None:
        return input.credential
    if old is None:
        raise ValidationError("credential: required on a first add", reason=CREDENTIAL_REQUIRED)
    if moved:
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


def _needs_secret(a: EngineAdapter, c: Candidate) -> bool:
    """Whether `c` logs in with a secret of the caller's. Never an `obo` source: its sealed
    credential is the key its grants are signed with, which no caller sends and no
    checklist or upstream login is handed."""
    return c.credential_mode != "obo" and a.needs_secret(c)


def _opened_key(sealed: str) -> Ed25519PrivateKey | None:
    """The key an `obo` source's sealed credential opens as; None when it does not."""
    try:
        return registrations.signing_key(sealed)
    except ValueError:
        return None


def _signing_key_pair(live: SourceRow | None, candidate: Candidate) -> tuple[str, str]:
    """An `obo` source's key pair, (sealed private key, public PEM): the live head's while
    the source connects to the same upstream, which pinned it, else a new one, so a grant
    sent to another upstream never verifies where the source connected before. A kept key
    that does not open refuses the re-add, as `_secret` refuses a stored credential that
    does not open: a replica that lacks the key's sealing root would otherwise replace a
    key the others still open, and a new key is the admin's own act (`_OBO_NEW_KEY`)."""
    if (
        live is not None
        and live.credential_mode == "obo"
        and checklist.upstream(live) == checklist.upstream(candidate)
    ):
        if (key := _opened_key(live.credential_enc)) is None:
            raise ValidationError(_OBO_KEY_UNOPENED)
        return live.credential_enc, hop_grant.public_pem(key.public_key())
    private, public = hop_grant.new_key()
    return seal(CREDENTIAL_PURPOSE, private), public


def _added_row(
    c: Candidate,
    merged: LiveSourceAddInput,
    kept: SourceRow | None,
    *,
    sealed: str,
    moved: bool,
    checked: dict[str, Any],
    objects_json: str,
    ad_hoc: tuple[int, str],
    admitted: registration_tiers.Admitted,
) -> dict[str, Any]:
    """The registration row an add writes, but its version: from the candidate and the
    merged input, keeping the live head's identity and approval, with the ad hoc switch
    `ad_hoc` (its value, who turned it on) and the tier it was `admitted` with. A moved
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
        "ad_hoc_sql": ad_hoc[0],
        "ad_hoc_sql_by": ad_hoc[1],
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
        "tier": admitted.tier,
        "tier_override": admitted.tier_override,
    }


def _add_plan(
    input: LiveSourceAddInput, live: SourceRow | None
) -> tuple[str, EngineAdapter, LiveSourceAddInput, Candidate]:
    """An add's engine, its adapter, the add merged over the live head `live` (None for a
    first add, or one after a remove) and the candidate it would store, refused before any
    connection for an engine other than the head's, an option the engine does not take,
    or a credential sent for an `obo` source."""
    sent = input.model_fields_set  # what the caller wrote: the merge fills in the rest
    if live is not None and "engine" in sent and input.engine != live.engine:
        raise ValidationError(_OTHER_ENGINE)
    engine = live.engine if live is not None else input.engine
    a = _adapter(engine)
    if refused := sorted(a.refused & sent):
        raise ValidationError(f"`{refused[0]}` is not an option of a {engine} source")
    merged = _merged(input, sent, live, a)
    candidate = _candidate(merged, a, engine, sent=sent)
    if candidate.credential_mode == "obo" and merged.credential is not None:
        raise ValidationError(_OBO_CREDENTIAL)
    return engine, a, merged, candidate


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
    # A tier that differs from the deployment's, sent with no reason, is refused before
    # the checklist contacts anything.
    actor, at = writer_actor("explicit"), utc_now()
    admitted = await registration_tiers.admit(input, live, actor=actor, at=at)
    engine, a, merged, candidate = _add_plan(input, live)
    # The switch keeps its own rule: left out, it keeps the stored role, which the merge
    # would read back as a bool; sent as null, it takes its default, off. Refused before
    # any connection.
    wanted = bool(input.ad_hoc_sql) if "ad_hoc_sql" in input.model_fields_set else None
    # The claim below refuses a head other than `live`, so this holds for the head too.
    moved = live is not None and _moved(a, candidate, live)
    ad_hoc = _ad_hoc_switch(current_auth(), org, wanted, live, moved=moved)
    needed = _needs_secret(a, candidate)
    secret = _secret(merged, live, needed, moved=moved)
    key_pair = (
        _signing_key_pair(live, candidate)
        if engines.holds_signing_key(engine, candidate.credential_mode)
        else None
    )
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
        # The deployment's tier may have changed while the checklist ran.
        admitted = await registration_tiers.admit(input, kept, actor=actor, at=at)
        if kept is not None:
            results = _kept_golden(kept, results, moved=moved)
        sealed = ""
        if key_pair is not None:
            sealed, public = key_pair
            options = json.loads(candidate.engine_json or "{}") | {PUBLIC_KEY_FIELD: public}
            candidate = replace(candidate, engine_json=json.dumps(options, sort_keys=True))
        elif needed:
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
            ad_hoc=ad_hoc,
            admitted=admitted,
        )
        row["version"] = await sources.next_version(org, ns, name)
        await registrations.write(org, ns, started, source=row)
    input._ad_hoc_stored = ad_hoc[0]
    input._tier_audit = registration_tiers.audit(admitted)
    log.info("live source %s/%s add: %s", ns, name, row["check_state"])
    cards.schedule_refresh(org, ns, name, catalogue=True)
    answer = await _answer(SourceRow.of(row))
    # An add's answer always says how its tier checks, a source with none included.
    return answer.model_copy(
        update={"tier_check": environment_tier.view(admitted.check, admin=True)}
    )


async def handle_rotate(input: LiveSourceRotateInput) -> LiveSourceRow:
    started = int(time.time())
    await registrations.require_fleet()
    org, ns, name = input.org, input.namespace, input.name
    old = await _live_head(org, ns, name)
    registration_tiers.refuse_held(old)
    a = _adapter(old.engine)
    candidate = replace(checklist.candidate_of(old), login=input.login or old.login)
    if engines.holds_signing_key(old.engine, candidate.credential_mode):
        raise ValidationError(_OBO_ROTATE)
    if not a.needs_secret(candidate):
        raise ValidationError("this source holds no credential")
    # The claim below refuses a head other than `old`, so this holds for the head too.
    moved = _moved(a, candidate, old)
    ad_hoc_sql, ad_hoc_sql_by = _ad_hoc_switch(current_auth(), org, None, old, moved=moved)
    results, version, objects_json = await _checked(a, candidate, input.credential)
    async with registrations.writing(org, ns):
        head = await registrations.row(org, ns, name, fresh=True)
        if head is None or head.version != old.version:
            raise ValidationError(_CHANGED)
        await registrations.require_fleet()
        results = _kept_golden(head, results, moved=moved)
        row = await registrations.write_next(
            head,
            started,
            login=candidate.login,
            credential_enc=seal(CREDENTIAL_PURPOSE, input.credential),
            generation=head.generation + 1,
            objects_json=objects_json,
            ad_hoc_sql=ad_hoc_sql,
            ad_hoc_sql_by=ad_hoc_sql_by,
            pending_spec=(head.pending_spec or head.active_spec) if moved else head.pending_spec,
            **_checked_fields(results, candidate.login, version, spec_ready=bool(head.active_spec)),
        )
    input._ad_hoc_stored = ad_hoc_sql
    log.info("live source %s/%s rotate: %s", ns, name, row["check_state"])
    cards.schedule_refresh(org, ns, name)
    return await _answer(SourceRow.of(row))


async def _rechecked(a: EngineAdapter, head: SourceRow) -> tuple[list[CheckResult], str, str] | str:
    """The engine's checklist on the stored registration within `CHECKLIST_S`: (results,
    version, objects' description), or why it judged nothing: `_CUT` for a run cut at the
    bound, `_BUSY` for a login refused at the login's connection limit with no connection
    to borrow (`ConnectionsInUse`). A stored credential, or an `obo` source's key, that
    cannot be opened fails the login with no connection."""
    c = checklist.candidate_of(head)
    needed = _needs_secret(a, c)
    secret = unseal(CREDENTIAL_PURPOSE, head.credential_enc) if needed else ""
    if (needed and not secret) or (
        engines.holds_signing_key(head.engine, c.credential_mode)
        and _opened_key(head.credential_enc) is None
    ):
        return [checks.credential_unopened(head.engine)], "", ""
    try:
        async with asyncio.timeout(CHECKLIST_S):
            return await a.checklist(c, secret, principal=checklist.SERVICE_PRINCIPAL)
    except TimeoutError:
        return _CUT
    except checklist.ConnectionsInUse:
        return _BUSY


def _not_judged(
    why: str, row: SourceRow, *, pooled: bool = False
) -> ValidationError | checklist.ConnectionsInUse:
    """The refusal of a re-check that stored nothing, saying until when the last passing
    check stands: one that judged nothing (`_rechecked`), or, `pooled`, one that ran on a
    pooled connection with no passing login result stored to keep."""
    _, expires = registrations.serving_state(row, utc_now())
    stands = (
        f"the last passing check stands until {as_aware_utc(expires):%Y-%m-%d %H:%M} UTC."
        if expires is not None
        else "this live source has no passing check."
    )
    if why == _BUSY:
        ran = (
            "the checklist ran on a pooled connection, which proves no login, and no passing "
            "login result is stored; nothing was stored"
            if pooled
            else "the checklist did not run"
        )
        return checklist.ConnectionsInUse(
            f"The login's connection limit is in use, so {ran}; {stands} {checklist.ZERO_LIMIT}"
        )
    return ValidationError(
        f"The checklist did not finish within {CHECKLIST_S:.0f} seconds; {stands}",
        reason="check_timeout",
    )


async def recheck(org: str, ns: str, name: str, *, notify: bool) -> dict[str, Any] | None:
    """Run the stored registration's checklist again, every item but the golden one, which
    keeps what approval proved, and write the verdict: the row written, or None when the
    registration is gone, or changed or went while it was checked, so nothing was written.
    A failed run keeps the stored `check_ok_at` and objects, so a refused registration's
    age is never restarted; a run cut at `CHECKLIST_S` writes only `checked_at`, which puts
    the registration behind the others due, and refuses with `check_timeout`. A run whose
    login the target refused at the login's connection limit, with no idle connection of
    this process's pool to run on, writes nothing and refuses with `ConnectionsInUse`: a
    busy role is no verdict on the registration, and the next pass tries again. A run on
    an idle pooled connection judges no login (`checks.judged`): the login keeps its stored
    result and the passing check its time, and with no passing login result stored the run
    writes nothing and refuses as a busy one does. With
    `notify`, every run that reads refused tells the owners (`notices.notify_owner`): the
    inbox keeps one notice per registration and UTC day, and the audit row and the metric
    count the turn to refused once. Under `enforce` with the implicit listing on it refuses
    before it runs while this process has not read the approved live hosts
    (`egress_hosts.unread`): item 1 would refuse a host only they list, and the refused
    state would stand until the next run. A run that stored a description of the tables
    its cards show otherwise, or that ends a refusal, schedules the registration's cards
    run (`cards.schedule_refresh`), which runs outside the caller and its pass. A
    registration held for its tier (`registration_tiers.held`) is neither checked nor
    written: its stored row is returned as it is, since the check would reach the
    upstream the hold keeps it from."""
    if egress_hosts.unread():
        raise BackendUnavailableError(
            "the approved live source hosts are not read yet; check again shortly",
            retry_after_s=int(egress_hosts.REFRESH_S),
        )
    started = int(time.time())
    head = await registrations.row(org, ns, name, fresh=True)
    if head is None or head.deleted:
        return None
    if registration_tiers.held(head):
        # A source held for its tier is contacted by no check: its stored row stands.
        return head.columns()
    a = _adapter(head.engine)
    ran = await _rechecked(a, head)
    if ran == _BUSY:
        metrics.record_live_check_failure(reason=_BUSY)
        raise _not_judged(_BUSY, head)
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
        if isinstance(ran, str):
            await registrations.write_next(current, started, checked_at=now, actor=actor)
            metrics.record_live_check_failure(reason=ran)
            raise _not_judged(ran, current)
        found, version, objects_json = ran
        results, unjudged = checks.judged(found)
        kept = [
            r
            for r in checks.results_of(current.check_items, engine=current.engine)
            if r.code == "golden" or (unjudged and r.code == "login")
        ]
        if unjudged and not any(r.code == "login" and r.ok for r in kept):
            # No passing login is stored: a run that judged none would read ready without one.
            metrics.record_live_check_failure(reason=_BUSY)
            raise _not_judged(_BUSY, current, pooled=True)
        results = checks.merge(kept, results)
        ok = all(r.ok for r in results)
        row = await registrations.write_next(
            current,
            started,
            actor=actor,
            checked_at=now,
            check_ok_at=now if ok and not unjudged else current.check_ok_at,
            check_items=json.dumps(checks.items_of(results, login=current.login)),
            check_state=checks.registration_state(results, spec_ready=bool(current.active_spec)),
            objects_json=objects_json if ok else current.objects_json,
            server_version=version or current.server_version,
        )
    # A column, a type, a key, a comment or a row band changed on the target: its cards
    # follow. A row count alone moves at every insert, and no card shows it. A refusal
    # that ends does too: a cards run skips a refused registration, so one refused at its
    # add, rotate or approval has no cards of the description it stored.
    ended = current.check_state == "refused" and row["check_state"] != "refused"
    if ended or schema_cards.schema_changed(current.objects_json, row["objects_json"]):
        cards.schedule_refresh(org, ns, name)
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
        await _live_head(org, ns, name)
        raise ValidationError(_CHANGED_UNDER_CHECK)
    checked = SourceRow.of(row)
    # A source held for its tier was not checked: the refusal says what releases it.
    registration_tiers.refuse_held(checked)
    return await _answer(checked)


def remove_summary(
    name: str,
    namespace: str,
    *,
    found: bool,
    applied: bool,
    sealed: bool,
    operations: int,
    cards_left: cards.Retirement,
) -> str:
    """What a remove answers, which the CLI prints as it is: what it removes, then what
    becomes of the source's schema cards when it has any, naming those a legal hold kept,
    or kept while the holds could not be read, or for a dry run would keep. For a name no
    source holds, what becomes of the cards left under it: those an applied remove retired,
    or a dry run would retire, and those kept."""
    counted = " and ".join(
        f"{n} kept {why}"
        for why, n in (
            ("under a legal hold", cards_left.held),
            ("while the legal holds could not be read", cards_left.unread),
        )
        if n
    )
    kept = f", except {counted}" if counted else ""
    if not found:
        missing = f"No live source named {name} in {namespace}"
        if cards_left.retired:
            verb = "were retired" if applied else "would be retired"
            return f"{missing}; the schema cards left under its name {verb} from search{kept}."
        if counted:
            verb = "was retired" if applied else "would be retired"
            return f"{missing}; no schema card left under its name {verb} from search: {counted}."
        return f"{missing}; nothing was removed."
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
    removed = f"Removed {what}." if applied else f"Removes {what}."
    if cards_left.retired:
        verb = "were retired" if applied else "would be retired"
        return f"{removed} Its cards {verb} from search{kept}."
    if counted:
        verb = "was retired" if applied else "would be retired"
        return f"{removed} None of its cards {verb} from search: {counted}."
    return removed


async def handle_remove(input: LiveSourceRemoveInput) -> LiveSourceRemoveOutput:
    """A dry run reads the head under the namespace's claim and writes nothing, then counts
    the documents under the name's card prefix and those a legal hold would keep, for a
    name no source holds too. An applied remove holds the registration's cards claim, which
    refuses it before anything is retired while a card write is owed to ClickHouse, and
    retires every document under the name's card prefix, a removed source's too (one a
    legal hold keeps, or holds that cannot be read, stays, and is counted). For a live
    source it then writes the tombstone under the namespace's claim, waiting up to
    WRITE_WAIT_S for it, and refreshes the namespace's catalogue index. A failed retirement
    or tombstone fails the remove, which may be sent again, and schedules a cards run,
    which writes again the cards of the source that still serves."""
    started = int(time.time())
    org, ns, name = input.org, input.namespace, input.name

    def answer(
        head: SourceRow | None, operations: int, left: cards.Retirement
    ) -> LiveSourceRemoveOutput:
        # `left`: what the retirement of the name's cards did, or a dry run's would do.
        found = head is not None and not head.deleted
        return LiveSourceRemoveOutput(
            removed=found,
            dry_run=not input.apply,
            name=name,
            operations=operations,
            cards_retired=left.retired,
            cards_kept=left.kept,
            summary=remove_summary(
                name,
                ns,
                found=found,
                applied=input.apply,
                sealed=bool(head and head.credential_enc),
                operations=operations,
                cards_left=left,
            ),
        )

    if not input.apply:
        operations = 0
        async with registrations.writing(org, ns):
            head = await registrations.row(org, ns, name, fresh=True)
            if head is not None and not head.deleted:
                operations = await sources.count_operations(org, ns, name, head.active_spec)
        # What an applied remove of the name would retire, and keep under a hold.
        left = await cards.left_under(org, ns, name)
        log.info("live source %s/%s remove: dry run", ns, name)
        return answer(head, operations, left)
    await registrations.require_fleet()
    async with cards.retiring(org, ns, name):
        head = await registrations.row(org, ns, name, fresh=True)
        serving = head is not None and not head.deleted
        try:
            left = await cards.retire_registration(org, ns, name, requester=acting_actor())
            if not serving:
                return answer(None, 0, left)
            async with registrations.writing(org, ns, wait_s=registrations.WRITE_WAIT_S):
                # Read again: a re-add or a rotate since is removed as it stands now.
                head = await registrations.row(org, ns, name, fresh=True)
                if head is None or head.deleted:
                    return answer(None, 0, left)
                operations = await sources.count_operations(org, ns, name, head.active_spec)
                # The removed row keeps neither the credential nor a tier override's
                # reason, an admin's own words.
                await registrations.write_next(
                    head,
                    started,
                    deleted=1,
                    credential_enc="",
                    tier_override="",
                    check_state="refused",
                )
        except BaseException:
            if serving:
                # Some cards may be gone while the source serves on: a cards run, which
                # waits for the cards claim this remove holds, writes them again.
                cards.schedule_refresh(org, ns, name)
            raise
    cards.publish(org, ns)
    log.info("live source %s/%s remove: applied", ns, name)
    return answer(head, operations, left)


async def _admitted(ns: str, ops: Iterable[ActiveOp], reach: LiveReach) -> list[ActiveOp]:
    """The approved operations of one registration that the caller's role and subject
    admit: an operation whose audience the caller is not in, or whose verdict could not
    be read, is left out."""
    return [a for a in ops if await reach.audience_admits(ns, a.operation.audience)]


def _operation_card(row: SourceRow, active: ActiveOp) -> LiveOperationCard:
    op = active.operation
    form = spec.canonical_operation(op)
    return LiveOperationCard.model_validate(
        {
            "id": op.id,
            "address": f"{row.namespace}/{row.source_name}/{op.id}",
            "kind": op.kind,
            "title": op.title,
            "description": op.description,
            "tags": form["tags"],
            "params": form["params"],
            "columns": form["columns"],
            "probe_state": active.shown_state,
            "probed_at": active.probed_at,
            "probe_reason": active.probe_reason,
            "credential_mode": op_mode(op, row),
            # An approved POST is one the admin attested: a spec with an unattested one
            # is never stored.
            "attested": "live_op" in op.body and mapped.sends_post(op.body["live_op"]),
        }
    )


async def _answer(row: SourceRow, ops: Iterable[ActiveOp] | None = None) -> LiveSourceRow:
    """A namespace admin's answer to a change of `row`, with every operation of its
    approved spec: `ops`, or read when the caller does not hold them."""
    if ops is None:
        ops = await spec_store.active_ops(row.org, row.namespace, row.source_name, row.active_spec)
    return view(row, admin=True, operations=[_operation_card(row, a) for a in ops])


# The columns of a namespace admin's list row that the namespace's leg states fill.
_LEG_FIELDS: Final = frozenset({"breaker", "opened_at", "outcomes_24h"})
# One namespace's leg states, kept for half the dashboard's 30 s poll of the list: an open
# breaker shows within one refresh, and open tabs share one read of a day of audit rows.
# not a setting: tied to the dashboard's poll interval
_LEG_STATES_TTL_S: Final = 15.0
_LEG_STATES: TtlCache[tuple[str, str], dict[str, broker.LiveLegState]] = TtlCache(
    _LEG_STATES_TTL_S, name="live.leg_states", maxsize=4096
)


async def _leg_states(org: str, ns: str) -> dict[str, broker.LiveLegState] | None:
    """{source id: its live legs across the deployment} of one namespace; None when the
    audit read failed, noted `leg_states_unread`, which is not kept."""
    if (hit := _LEG_STATES.get((org, ns))) is not None:
        return hit
    started = time.monotonic()
    try:
        states = {s.source_id: s for s in await broker.leg_states(org, [ns])}
    except Exception as e:  # noqa: BLE001 — health columns must not fail the list; they read null
        log.info("live.source.list: leg states unread: %s", type(e).__name__)
        degradations.partial("live.source.list", "leg_states_unread", type(e).__name__)
        return None
    _LEG_STATES.put((org, ns), states, started=started)
    return states


# What `_admin_columns` reads at once: the leg states, the rates and the pending specs.
_AdminReads = tuple[
    dict[str, broker.LiveLegState] | None,
    dict[str, KnowledgeSourceRate] | None,
    list[LivePendingSpec | None] | None,
]


async def _unasked() -> None:
    """The answer of a read the caller's projection leaves out."""
    return None


async def _admin_columns(
    org: str, ns: str, rows: Sequence[SourceRow], asked: AbstractSet[str]
) -> list[dict[str, Any]]:
    """Each row's columns a namespace admin alone is shown, from the reads the projection
    `asked` needs, run at once: the breaker and outcomes from the namespace's leg states,
    the rate from the budgets the rows' legs draw on (`broker.budget_prefix`) and the spec
    waiting for approval. A read that failed leaves its columns null; a row with no leg in
    the last day reads closed."""
    # Imported here: the live plane loads no knowledge app module at import time.
    from server.knowledge.app import sync_health

    prefixes = (
        {r.source_id: broker.budget_prefix(r.registration()) for r in rows}
        if "rate" in asked
        else {}
    )
    # A read that raises stops the others: none outlives the answer.
    states, rates, pending = cast(
        _AdminReads,
        await gather_or_cancel(
            _leg_states(org, ns) if asked & _LEG_FIELDS else _unasked(),
            sync_health.rate_views_for(org, prefixes, admin=True, op="live.source.list"),
            _pending_specs(org, rows) if "pending" in asked else _unasked(),
        ),
    )
    read = states is not None
    out = []
    for r, p in zip(rows, pending or [None] * len(rows), strict=True):
        s = states.get(r.source_id) if states is not None else None
        out.append(
            {
                "breaker": s.breaker if s else ("closed" if read else None),
                "opened_at": s.opened_at if s else None,
                "outcomes_24h": dict(s.outcomes_24h) if s else ({} if read else None),
                "org_cap": settings.live_legs_in_flight_per_org,
                "rate": rates.get(r.source_id) if rates is not None else None,
                "pending": p,
            }
        )
    return out


async def _pending_specs(org: str, rows: Sequence[SourceRow]) -> list[LivePendingSpec | None]:
    """Each row's spec waiting for approval and what approving it changes (`_pending`),
    from one read of the rows' pending and approved specs; None for a row with none. A
    read that failed leaves every row's null, noted `pending_unread`."""
    keys = [
        (r.namespace, r.source_name, digest)
        for r in rows
        if r.pending_spec
        for digest in (r.pending_spec, r.active_spec)
    ]
    if not keys:
        return [None] * len(rows)
    try:
        stored = await spec_store.keyed_rows(org, keys)
    except Exception as e:  # noqa: BLE001 — a pending spec must not fail the list; it reads null
        log.info("live.source.list: pending specs unread: %s", type(e).__name__)
        degradations.partial("live.source.list", "pending_unread", type(e).__name__)
        return [None] * len(rows)
    return [_pending(r, stored) for r in rows]


def _pending(
    row: SourceRow, stored: Mapping[tuple[str, str, str], Sequence[Mapping[str, Any]]]
) -> LivePendingSpec | None:
    """The spec `row` waits to approve, from the `stored` rows of each (namespace, name,
    digest), with what approving it changes and its hosts the outbound allowlist does not
    list read now; None with none, or with no whole spec stored under its digest."""
    if not row.pending_spec:
        return None
    ns, name = row.namespace, row.source_name
    new = spec_store.set_spec_of(
        stored.get((ns, name, row.pending_spec), ()), namespace=ns, name=name
    )
    if new is None:
        return None
    # A move to another target leaves the approved spec waiting again: no change, and no
    # time it was set, since the approval rewrote its rows.
    moved = row.pending_spec == row.active_spec
    active = (
        new.spec
        if moved
        else spec_store.spec_of(
            stored.get((ns, name, row.active_spec), ()), namespace=ns, name=name
        )
    )
    return LivePendingSpec(
        digest=row.pending_spec,
        diff=LiveSpecDiff.model_validate(asdict(spec.spec_diff(active, new.spec))),
        hosts_added=egress_hosts.pending_hosts(row),
        set_by=new.set_by,
        set_at=None if moved else new.set_at,
    )


async def _catalogue_cards(
    org: str,
    ns: str,
    rows: Sequence[SourceRow],
    hidden: Mapping[str, AbstractSet[str]],
    *,
    admin: bool,
) -> dict[str, list[LiveCatalogueState]]:
    """{source name: its catalogue cards} (`catalogues.card_states`): the catalogues a
    reader's approved spec declares, or a namespace admin's spec waiting for approval,
    else the approved one, from one read of the specs' headers and one of the
    namespace's catalogue states, run at once, less the cards of the operations `hidden`
    from the caller by source name. A read that failed leaves every row's empty, noted
    `catalogues_unread`."""
    newest = {
        r.source_name: (r.pending_spec if admin and r.pending_spec else r.active_spec) for r in rows
    }
    try:
        heads, states = cast(
            tuple[dict[tuple[str, str], Mapping[str, Any]], dict[str, CatalogState]],
            await gather_or_cancel(
                spec_store.headers(org, [(ns, n, d) for n, d in newest.items()]),
                catalogues.namespace_states(org, ns),
            ),
        )
    except Exception as e:  # noqa: BLE001 — catalogue cards must not fail the list; they read empty
        log.info("live.source.list: catalogues unread: %s", type(e).__name__)
        degradations.partial("live.source.list", "catalogues_unread", type(e).__name__)
        return {}
    declared = {
        r.source_name: (
            readable(heads.get((ns, r.source_name), {}).get(spec.CATALOGUES, ()))[0],
            newest[r.source_name] == r.active_spec,
        )
        for r in rows
    }
    return {
        name: [c for c in cards if c.operation not in hidden.get(name, ())]
        for name, cards in catalogues.card_states(states, declared, admin=admin).items()
    }


async def handle_list(input: LiveSourceListInput) -> LiveSourceListOutput:
    org, ns = input.org, input.namespace
    # An unknown field is refused before any read. A projection that leaves out the
    # operations, the breaker and outcomes, the rate or the pending spec reads none of them.
    keep = read_projection.resolve(
        LiveSourceRow, input.fields, always=frozenset({"name", "source_id"})
    )
    asked = keep if keep is not None else frozenset(LiveSourceRow.model_fields)
    # An unverifiable verdict hides what only an admin is shown, and marks the request
    # the server's.
    admin = await authz.row_in_scope(org, ns, Role.ADMIN)
    found = await sources.list_namespace(org, ns, input.limit)
    rows = [SourceRow.of({**r, "credential_enc": ""}) for r in found]
    keys = [(r.namespace, r.source_name, r.active_spec) for r in rows]
    shows_ops = "operations" in asked
    shows_catalogues = "catalogues" in asked and bool(rows)
    # A catalogue card names its operation: one the caller is not shown hides its card.
    active = await spec_store.active_operations(org, keys) if shows_ops or shows_catalogues else {}
    reach = broker.request_reach(current_auth())
    ops = {r.source_name: active.get(r.key[1:], ()) for r in rows}
    admitted = {name: await _admitted(ns, held, reach) for name, held in ops.items()}
    shown = [
        view(
            r,
            admin=admin,
            operations=[_operation_card(r, a) for a in admitted[r.source_name]],
        )
        for r in rows
    ]
    hidden = {
        name: {a.operation.id for a in held} - {a.operation.id for a in admitted[name]}
        for name, held in ops.items()
    }
    # A read that raises stops the other: none outlives the answer.
    columns, cards = cast(
        tuple[list[dict[str, Any]] | None, dict[str, list[LiveCatalogueState]] | None],
        await gather_or_cancel(
            _admin_columns(org, ns, rows, asked) if admin and rows else _unasked(),
            _catalogue_cards(org, ns, rows, hidden, admin=admin)
            if shows_catalogues
            else _unasked(),
        ),
    )
    if columns is not None:
        shown = [v.model_copy(update=c) for v, c in zip(shown, columns, strict=True)]
    if cards is not None:
        shown = [v.model_copy(update={"catalogues": cards.get(v.name, [])}) for v in shown]
    if keep is not None:
        for v in shown:
            v._projection = keep
    return LiveSourceListOutput(sources=shown)


# ---- the spec: set it for approval, approve it by digest

# The fix a spec refusal of a changed registration asks for.
_CHANGED_SPEC = "the source changed while the spec was checked; nothing was stored; send it again"
_CHANGED_APPROVAL = (
    "the source changed while its spec was checked; nothing was stored; approve again"
)


def set_spec_audit_subject(
    input: LiveSourceSetSpecInput, response: Mapping[str, Any]
) -> dict[str, Any]:
    """What an audit row of a spec set records: its digest, how many operations it holds
    (a database's `operations` or a mapped source's `live_ops`) and the state it left,
    never its text, which its stored rows hold. `response` is the answer as the transport
    dumped it."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
        "digest": response["digest"],
        "operations": len(input.spec.get("operations") or input.spec.get("live_ops") or ()),
        "state": response["state"],
    }


def approve_audit_subject(
    input: LiveSourceApproveInput, response: Mapping[str, Any]
) -> dict[str, Any]:
    """What an audit row of an approval records: the digest, how many operations it
    activated (the answer lists every one) and the check state it left."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
        "digest": input.digest,
        "operations": len(response["operations"]),
        "state": response["check_state"],
    }


def _spec_engine(engine: str) -> tuple[SpecParser, SpecCheck, EngineAdapter]:
    """How an engine parses a spec, its entity catalogues read around the engine's parser,
    and proves it with golden parameters, and its adapter; an engine without both serves
    no spec."""
    a = engines.adapter(engine)
    if a is None or a.parse_spec is None or a.check_spec is None:
        raise ValidationError(
            f"this deployment does not serve specs for {engine} sources",
            reason="engine_unavailable",
        )
    return spec.with_catalogues(a.parse_spec), a.check_spec, a


async def _live_head(org: str, ns: str, name: str) -> SourceRow:
    head = await registrations.row(org, ns, name, fresh=True)
    if head is None or head.deleted:
        raise NotFoundError(f"no live source named {quoted_name(name)} in {quoted_scope(org, ns)}")
    return head


def _check_card_tables(parsed: Spec, head: SourceRow) -> None:
    """Refuse card text that names a table the registration may not read, or a column
    its table lacks as the last checklist described it (422 `card_unknown`)."""
    described = {o.object: o for o in schema_text.objects_from_json(head.objects_json)}
    refusal = schema_cards.override_refusal(parsed.header, head.objects, described)
    if refusal is not None:
        raise ValidationError(refusal.sentence, reason="card_unknown", field=refusal.field)


def _lint_cards(parsed: Spec, a: EngineAdapter) -> None:
    """The card lint of every agent-facing text of the spec: the source's description,
    each table's card text, each operation's title, description and tags, and each
    parameter's description. A refusing finding answers 422 `description_lint` with every
    refusing finding, and nothing is stored. No link is allowed: a card names no origin a
    link could go to."""
    # Imported here: the live plane loads no knowledge app module at import time.
    from server.knowledge.app import catalog_admin
    from server.knowledge.domain import catalog_card as card

    names, phrases = catalog_admin.registry_names(), catalog_admin.phrases()

    def lint(text: str, at: str, most: int) -> list[card.LintFinding]:
        if not text:
            return []
        return card.lint(
            text, field=at, max_chars=most, origins=(), registry_names=names, phrases=phrases
        )

    found: list[card.LintFinding] = []
    described = parsed.header.get("description")
    if isinstance(described, str):
        found += lint(described, "description", spec.CARD_DESCRIPTION_MAX)
    for obj, text in sorted(schema_cards.overrides_of(parsed.header).items()):
        at = f"cards.{obj}"
        found += lint(text.description or "", f"{at}.description", spec.CARD_DESCRIPTION_MAX)
        for column, said in sorted(text.columns.items()):
            found += lint(said, f"{at}.columns.{column}", spec.CARD_COLUMN_TEXT_MAX)
    # A parsed spec holds its operations in the order sent, which each path counts.
    # The engine names each path by the key its set sent (`EngineAdapter.op_field`).
    for i, op in enumerate(parsed.operations.values()):
        found += lint(op.title, a.op_field(i, op, ("title",)), card.DESCRIPTION_MAX)
        found += lint(op.description, a.op_field(i, op, ("description",)), card.DESCRIPTION_MAX)
        found += card.check_tags(op.tags, field=a.op_field(i, op, ("tags",)))
        for j, p in enumerate(op.params):
            at = a.op_field(i, op, ("params", j, "description"))
            found += lint(p.description, at, card.ITEM_DESCRIPTION_MAX)
    if refused := card.refusing(found):
        first = refused[0]
        raise ValidationError(
            f'{first.field}: {first.rule} ("{first.detail}"); a card describes data and '
            "instructs no agent",
            reason="description_lint",
            findings=[asdict(f) for f in refused[:_FINDINGS_MAX]],
        )


def _spec_refusal(refusals: Sequence[spec.SpecRefusal]) -> ValidationError:
    return ValidationError(
        spec.sentence(refusals[0]),
        reason="spec_invalid",
        findings=[asdict(r) | {"sentence": spec.sentence(r)} for r in refusals[:_FINDINGS_MAX]],
    )


def _diff_output(
    source: SourceRow, digest: str, state: str, active: Spec | None, new: Spec
) -> LiveSourceSetSpecOutput:
    diff = spec.spec_diff(active, new)
    return LiveSourceSetSpecOutput.model_validate(
        {
            "name": source.source_name,
            "digest": digest,
            "state": state,
            "added": list(diff.added),
            "changed": list(diff.changed),
            "removed": list(diff.removed),
            "changes": [asdict(c) for c in diff.changes],
            "header": asdict(diff.header) if diff.header is not None else None,
            "catalogue_changes": [asdict(c) for c in diff.catalogue_changes],
            "hosts_added": egress_hosts.pending_hosts(source),
        }
    )


def _refuse_bound_audiences(kinds: Mapping[str, EntitySpec], name: str, parsed: Spec) -> None:
    """Refuse a spec that gives an operation one of `kinds` binds to an audience (422
    `bound_operation_audience`): every reader of the kind's records is handed the call."""
    found = catalogues.bound_audiences(kinds, name, parsed)
    if found:
        raise ValidationError("; ".join(found), reason="bound_operation_audience")


async def _check_bound_audiences(org: str, ns: str, name: str, parsed: Spec) -> None:
    """`_refuse_bound_audiences` against the namespace's entity kinds as they are now, read
    only for a spec with an operation that has an audience."""
    if catalogues.has_audience(parsed):
        _refuse_bound_audiences(await catalogues.entity_kinds(org, ns), name, parsed)


async def _check_catalogues(
    kinds: Mapping[str, EntitySpec], ns: str, head: SourceRow, parsed: Spec
) -> None:
    """Refuse a spec's entity catalogues until every live replica reads them (503
    `rollout_incomplete`: an older build would approve or rewrite the spec without them),
    and any catalogue a check against the namespace's entity kinds `kinds` refuses (422,
    `reason` the first problem's code), before anything is stored."""
    await machines.require_fleet(get_client(), ENTITY_CATALOG_MIGRATION)
    found = catalogues.problems(kinds, ns, head, parsed)
    if found:
        raise ValidationError(
            "; ".join(p.text for p in found),
            reason=found[0].code,
            problems=[{"code": p.code, "operation": p.operation} for p in found],
        )


def _golden_stands(row: SourceRow) -> bool:
    """Whether the golden check passed on the registration's target as it is: a move to
    another target drops it."""
    return any(
        r.code == "golden" and r.ok for r in checks.results_of(row.check_items, engine=row.engine)
    )


async def handle_set_spec(input: LiveSourceSetSpecInput) -> LiveSourceSetSpecOutput:
    started = int(time.time())
    await registrations.require_fleet()
    org, ns, name = input.org, input.namespace, input.name
    head = await _live_head(org, ns, name)
    parse, _, a = _spec_engine(head.engine)
    parsed = parse(
        input.spec,
        namespace=ns,
        source_name=name,
        limits=head.limits,
        now=utc_now(),
        cluster_reads=head.cluster_reads,
        attest_read_posts=input.attest_read_posts,
    )
    if isinstance(parsed, list):
        raise _spec_refusal(parsed)
    _check_card_tables(parsed, head)
    _lint_cards(parsed, a)
    declared = bool(parsed.header.get(spec.CATALOGUES))
    if declared or catalogues.has_audience(parsed):
        # One read of the entity kinds as they are now serves both checks.
        kinds = await catalogues.entity_kinds(org, ns)
        _refuse_bound_audiences(kinds, name, parsed)
        if declared:
            await _check_catalogues(kinds, ns, head, parsed)
    active = await spec_store.read(org, ns, name, head.active_spec)
    async with registrations.writing(org, ns):
        cur = await registrations.row(org, ns, name, fresh=True)
        if cur is None or cur.deleted or cur.version != head.version:
            raise ValidationError(_CHANGED_SPEC)
        # The approved spec sent again withdraws another pending one, and waits for
        # approval itself only where its golden check does not stand: after a move to
        # another target. Its rows stay active.
        approved = parsed.digest == cur.active_spec
        pending = "" if approved and _golden_stands(cur) else parsed.digest
        state = "pending" if pending else "unchanged"
        if approved and cur.pending_spec == pending:
            return _diff_output(cur, parsed.digest, state, active, parsed)
        await registrations.require_fleet()
        now, actor = naive_utc_now_ms(), writer_actor("explicit")
        rows = [] if approved else spec_store.pending_rows(cur, parsed, actor=actor, now=now)
        # The pending spec replaced retires, unless it is the approved one a move left
        # pending.
        if cur.pending_spec not in ("", pending, cur.active_spec):
            superseded = await spec_store.rows(org, ns, name, cur.pending_spec)
            rows += spec_store.retired_rows(superseded, actor=actor, now=now)
        await registrations.write_next(cur, started, specs=rows, pending_spec=pending)
    log.info("live source %s/%s spec set: %s", ns, name, state)
    return _diff_output(cur, parsed.digest, state, active, parsed)


async def handle_approve(input: LiveSourceApproveInput) -> LiveSourceRow:
    started = int(time.time())
    await registrations.require_fleet()
    org, ns, name = input.org, input.namespace, input.name
    head = await _live_head(org, ns, name)
    registration_tiers.refuse_held(head)
    parse, check, a = _spec_engine(head.engine)
    if head.pending_spec != input.digest:
        raise ValidationError(
            "this digest is not the source's pending spec; approve the digest "
            "live.source.set_spec answered",
            reason="digest_mismatch",
        )
    stored = await spec_store.rows(org, ns, name, input.digest)
    pending = spec_store.spec_of(stored, namespace=ns, name=name)
    if pending is None or pending.digest != input.digest:
        raise ValidationError(
            "the pending spec is incomplete; set it again", reason="spec_incomplete"
        )
    # Checked again against the source as it is now: a re-add may have narrowed its limits.
    again, attested = a.spec_input(pending)
    checked = parse(
        again,
        namespace=ns,
        source_name=name,
        limits=head.limits,
        now=utc_now(),
        cluster_reads=head.cluster_reads,
        attest_read_posts=attested,
    )
    if isinstance(checked, list):
        raise _spec_refusal(checked)
    # A kind may have bound one of the spec's operations since it was set: refused before
    # the golden check's upstream calls, and checked again under the claim below.
    await _check_bound_audiences(org, ns, name, pending)
    auth = current_auth()
    result = await check(
        registrations.engine_row(head),
        pending,
        deadline=time.monotonic() + APPROVE_CHECK_S,
        principal=principal_of(auth),
        # A person's operation runs with the approving person's own account, read only in
        # their own sign-in session: a bot, and a token minted by the person, have none.
        approver=signed_in_subject(auth),
    )
    if not result.ok:
        raise ValidationError(
            checks.refusal_text([result]),
            reason="check_failed",
            checks=checks.items_of([result], login=head.login),
        )
    # Settled: an activation the server has not answered keeps the claim until it can no
    # longer land, so a binding's register that takes the claim next reads it.
    async with registrations.writing(org, ns, settle_writes=True):
        cur = await registrations.row(org, ns, name, fresh=True)
        if cur is None or cur.deleted or cur.version != head.version:
            raise ValidationError(_CHANGED_APPROVAL)
        await registrations.require_fleet()
        # Again under the claim a binding's register holds across its check and write: a
        # kind may have bound one while the golden check ran.
        await _check_bound_audiences(org, ns, name, pending)
        now, actor = naive_utc_now_ms(), writer_actor("explicit")
        rows = spec_store.activation_rows(stored, approved_by=actor, now=now)
        # Approving the active digest again, after a move to another target, retires
        # nothing.
        if cur.active_spec and cur.active_spec != input.digest:
            prior = await spec_store.rows(org, ns, name, cur.active_spec)
            rows += spec_store.retired_rows(prior, actor=actor, now=now)
        results = checks.merge(checks.results_of(cur.check_items, engine=cur.engine), [result])
        # The golden check proves the operations, not the rest of the checklist: when
        # the checks last ran and last passed stay as they were.
        row = await registrations.write_next(
            cur,
            started,
            specs=rows,
            active_spec=input.digest,
            pending_spec="",
            generation=cur.generation + 1,
            check_items=json.dumps(
                checks.merge_items(cur.check_items, [result], login=cur.login, engine=cur.engine)
            ),
            check_state=checks.registration_state(results, spec_ready=True),
        )
    approved = SourceRow.of(row)
    egress_hosts.note_approved(approved)
    log.info("live source %s/%s spec approved: %s", ns, name, row["check_state"])
    # The approved card text and operations reach the schema cards and the catalogue.
    cards.schedule_refresh(org, ns, name, catalogue=True)
    # Each operation with its stored probe, as `live.source.list` reads it.
    stored_by_id = {str(r["operation"]): r for r in stored}
    ops = [
        spec_store.active_op(op, stored_by_id[op_id])
        for op_id, op in sorted(pending.operations.items())
    ]
    return await _answer(approved, ops)


async def reseal_registry(*, dry_run: bool, ch: Any) -> tuple[int, list[str]]:
    """`loom secrets reseal` of the sealed live source credentials. A namespace erasure
    deletes the namespace's rows, so each row is sealed again from a re-read under its
    namespace's claim, and written only while no erasure has reached the namespace since.
    A credential the scan read under the sealing root needs nothing and takes no claim.
    How many were resealed (with `dry_run`, would be), and the keys of those neither root
    opens."""
    count = 0
    lost: list[str] = []
    for seen in await sources.sealed_keys(ch=ch):
        if under_target(CREDENTIAL_PURPOSE, seen["credential_enc"]):
            continue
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

"""Register the worker source a preview showed, on the caller's own linked account.

The caller check comes first, as for the preview. Under the namespace's source lease,
which serializes every write of its sources, the registration checks the collection, the
erasure ledger and the name as `knowledge.source.add` does, the caller and the account
and approval again with their Postgres rows locked, and the preview's evidence against
them, then writes the one active worker row any path writes
(`sources.insert_worker_registration`) before the locks go (`account_fence`)."""

from __future__ import annotations

import dataclasses
import time
from datetime import datetime

from server.auth.context import current_auth
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.diagnostics import private_work
from server.core.errors import OverloadedError
from server.knowledge.api.models_worker_setup import (
    WorkerRegisterInput,
    WorkerRegisterOutput,
    WorkerRegisterStatus,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_writer
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_setup_source import (
    EvidenceStale,
    SetupRefused,
    account_fence,
    caller_agent,
    intent_of,
    open_evidence,
    require_caller,
    require_registrable,
    servable,
)
from server.knowledge.domain.mcp_worker_setup import (
    SetupRejection,
    WorkerSetupPlan,
    WorkerSetupRejected,
    confirm_worker_setup,
)
from server.knowledge.domain.mcp_worker_source import WorkerSourceRefused, encode_worker_source
from server.knowledge.store import sources as source_store


def _rejected(reason: SetupRejection) -> WorkerRegisterStatus:
    if reason in ("team_unavailable", "unsupported_mode", "storage_unqualified"):
        return "unavailable"
    # The preview no longer matches, or its evidence expired or no longer matches the
    # account, approval or selection.
    if reason in ("stale_preview", "selection_unverified"):
        return "stale"
    return "denied"


async def handle_worker_register(input: WorkerRegisterInput) -> WorkerRegisterOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerRegisterOutput(status="denied")
        try:
            owner = await require_worker_writer(auth, input.org, input.namespace)
        except WorkerSetupRefused:
            return WorkerRegisterOutput(status="denied")
        routes = current_routes()
        if routes is None or not servable(input):
            return WorkerRegisterOutput(status="unavailable")
        try:
            grant = open_evidence(input, input.evidence)
            async with source_ops.sources_lease(input.org, input.namespace):
                with sequential_reads():
                    await require_registrable(input.org, input.namespace, input.name, owner)
                # Stamped before the caller's authority is checked: an owner erasure keeps
                # only rows registered at or after its revocation cutoff, so one whose
                # authority came before that cutoff must not carry a later stamp.
                registered_at = naive_utc_now_seconds()
                # Pooled reads the knowledge lock does not fence run before its transaction.
                await require_caller(input, auth, owner)
                async with account_fence(input, owner, routes) as authority:
                    state = authority.state(
                        caller_agent(auth), grant.source_id, grant, int(time.time())
                    )
                    plan = confirm_worker_setup(
                        input.fingerprint, state=state, intent=intent_of(input)
                    )
                    await _write(input, plan, registered_at)
        except EvidenceStale:
            return WorkerRegisterOutput(status="stale")
        except SetupRefused as refusal:
            return WorkerRegisterOutput(status=refusal.status)
        except WorkerSetupRejected as refusal:
            return WorkerRegisterOutput(status=_rejected(refusal.reason))
        except WorkerSourceRefused:
            return WorkerRegisterOutput(status="denied")
        except OverloadedError:
            return WorkerRegisterOutput(status="overloaded")
    return WorkerRegisterOutput(status="ok", source_id=plan.source_id, name=input.name)


async def _write(input: WorkerRegisterInput, plan: WorkerSetupPlan, created_at: datetime) -> None:
    """Write the confirmed plan, never the submitted fields, as the registry's row."""
    row = encode_worker_source(
        org=plan.caller.org,
        namespace=plan.namespace,
        name=input.name,
        source_id=plan.source_id,
        owner=plan.caller.subject,
        config=plan.config,
        selection=plan.selection,
    )
    # A registration starts on no sync state, never on the one a removed source of this
    # name left, which its list entry would answer as its own; reset before the row goes
    # active.
    await source_store.write_state(
        plan.caller.org, plan.namespace, input.name, state_value="", detail={}
    )
    await source_store.insert_worker_registration(dataclasses.replace(row, created_at=created_at))

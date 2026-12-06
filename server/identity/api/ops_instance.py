"""The `instance.*` operations: a platform admin's exports, uploads and imports of whole
orgs, which the transfer worker runs. Wire models are in models_instance.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_instance import (
    BundleGetPartInput,
    BundlePart,
    BundlePutPartInput,
    InstanceExportInput,
    InstanceImportInput,
    Transfer,
    TransferDeleteInput,
    TransferGetInput,
    TransferListInput,
    TransferListOutput,
)
from server.identity.app import instance_transfers as h
from server.operations.base import Operation, Role


def _export_subject(inp: InstanceExportInput, response: Any) -> dict[str, Any]:
    return {"transfer_id": response["id"], "orgs": inp.orgs, "namespaces": inp.namespaces}


def _import_subject(inp: InstanceImportInput, response: Any) -> dict[str, Any]:
    """The map file stays out: `loom.audit_log` outlives erasures, and it names subjects."""
    return {
        "transfer_id": response["id"],
        "bundle_id": inp.bundle_id,
        "apply": inp.apply,
        "expect_plan": inp.expect_plan,
    }


def _op(name: str, inp: Any, out: Any, handler: Any, **kw: Any) -> Operation:
    # Every one is a platform admin's, on no namespace; the handler refuses any other token.
    return Operation(
        name=name,
        input_model=inp,
        output_model=out,
        handler=handler,
        required_role=Role.PLATFORM_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        **kw,
    )


OPERATIONS: list[Operation] = [
    _op(
        "instance.export",
        InstanceExportInput,
        Transfer,
        h.handle_export,
        idempotent=False,
        audit=True,
        audit_subject=_export_subject,
    ),
    _op(
        "instance.import",
        InstanceImportInput,
        Transfer,
        h.handle_import,
        idempotent=False,
        audit=True,
        audit_subject=_import_subject,
    ),
    _op("instance.transfer.get", TransferGetInput, Transfer, h.handle_get, idempotent=True),
    _op(
        "instance.transfer.list",
        TransferListInput,
        TransferListOutput,
        h.handle_list,
        idempotent=True,
    ),
    _op(
        "instance.transfer.delete",
        TransferDeleteInput,
        Transfer,
        h.handle_delete,
        idempotent=True,
        audit=True,
    ),
    # A bundle's bytes stay out of every diagnostic and the replay cache: neither part op
    # is idempotent, so no answer is kept for a retry.
    _op(
        "instance.bundle.put_part",
        BundlePutPartInput,
        Transfer,
        h.handle_put_part,
        idempotent=False,
        retains_no_payload=True,
    ),
    _op(
        "instance.bundle.get_part",
        BundleGetPartInput,
        BundlePart,
        h.handle_get_part,
        idempotent=False,
        retains_no_payload=True,
    ),
]

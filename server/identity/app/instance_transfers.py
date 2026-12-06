"""Handlers of the `instance.*` operations. They queue exports and imports, which the
`instance_transfers` worker runs (`server.cli.instance_jobs`), and move a stored bundle's
parts in and out. Only a platform admin's own token reaches them, with auth on: a bundle
holds whole orgs."""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from server.auth import machines, tenancy
from server.auth.authz import is_own_platform_admin
from server.auth.context import current_auth
from server.core import ch
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.api.models_instance import (
    BUNDLE_PART_BYTES,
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
from server.identity.store import instance_transfers as store
from server.memory.app.provenance import writer_actor
from server.settings import settings

# The kinds of transfer that store a bundle.
_BUNDLES = ("export", "upload")
# The migration that adds the transfer tables; an older replica's erasure saga has no step
# for them, so no bundle is stored while one serves in any deployment kind.
TRANSFERS_MIGRATION = 140  # tests/unit/test_instance_transfers.py ties it to the file


def _admin() -> str:
    """The requesting platform admin's actor; refused for anyone else, and with auth off."""
    auth = current_auth()
    if not settings.auth_actually_required() or auth is None or not is_own_platform_admin(auth):
        raise AuthInsufficientError(
            "instance transfers need a platform admin's own token, on a server with auth on"
        )
    return writer_actor()


def transfer(row: dict[str, Any]) -> Transfer:
    return Transfer.model_validate({**row, "result": json.loads(row["result"] or "{}")})


async def _get(transfer_id: str) -> dict[str, Any]:
    row = await store.get(transfer_id)
    if row is None or row["status"] == "deleted":
        raise NotFoundError(f"no transfer {transfer_id!r}")
    return row


async def _stored(transfer_id: str) -> dict[str, Any]:
    """A transfer whose bundle is stored: a ready export or upload."""
    row = await _get(transfer_id)
    if row["kind"] not in _BUNDLES or row["status"] != "ready":
        raise PreconditionFailedError(
            f"transfer {transfer_id} is a {row['status']} {row['kind']}, not a stored bundle"
        )
    return row


async def _new(kind: str, status: str, actor: str, **fields: Any) -> Transfer:
    row = store.new_row(kind, status, actor, settings.instance_bundle_retention_hours, **fields)
    await store.write(row)
    return transfer(row)


async def refuse_erased(row: dict[str, Any]) -> None:
    """Drop a stored bundle when an erasure of its orgs was requested since the transfer
    began: it may hold what the erasure deletes. A build that predates the erasure step
    that drops bundles, or an upload whose orgs were not read yet, leaves one behind."""
    if not row["orgs"] or not (erased := await store.erased_since(row["orgs"], row["created_at"])):
        return
    await store.drop_bundle(row["id"])
    error = f"erasures of its orgs were requested since it was stored ({', '.join(erased)})"
    await store.write(store.next_row(row, status="failed", error=error))
    raise PreconditionFailedError(f"transfer {row['id']}: {error}; export it again")


async def _require_rollout() -> None:
    if not await machines.fleet_at(ch.get_client(), TRANSFERS_MIGRATION):
        raise OverloadedError(
            "not every replica serves instance transfers yet; retry once the rollout is done",
            retry_after_s=30,
        )


async def handle_export(inp: InstanceExportInput) -> Transfer:
    actor = _admin()
    await _require_rollout()
    if missing := [o for o in inp.orgs if not await tenancy.is_held(o)]:
        raise ValidationError(f"this cell does not hold {', '.join(missing)}")
    return await _new(
        "export",
        "queued",
        actor,
        orgs=sorted(set(inp.orgs)),
        namespaces=sorted(set(inp.namespaces or ())),
    )


async def handle_import(inp: InstanceImportInput) -> Transfer:
    actor = _admin()
    bundle = await _stored(inp.bundle_id)
    await refuse_erased(bundle)
    return await _new(
        "import",
        "queued",
        actor,
        orgs=bundle["orgs"],
        bundle_id=inp.bundle_id,
        map_yaml=inp.map_yaml,
        apply=inp.apply,
        expect_plan=inp.expect_plan,
    )


async def handle_get(inp: TransferGetInput) -> Transfer:
    _admin()
    return transfer(await _get(inp.transfer_id))


async def handle_list(inp: TransferListInput) -> TransferListOutput:
    _admin()
    return TransferListOutput(transfers=[transfer(r) for r in await store.recent(inp.limit)])


async def handle_delete(inp: TransferDeleteInput) -> Transfer:
    _admin()
    row = await store.get(inp.transfer_id)
    if row is None:
        raise NotFoundError(f"no transfer {inp.transfer_id!r}")
    if row["status"] == "deleted":
        return transfer(row)  # a retried delete
    if row["status"] == "running":
        raise PreconditionFailedError(
            f"transfer {inp.transfer_id} is running: delete it once it ends"
        )
    if row["kind"] in _BUNDLES:
        await store.drop_bundle(row["id"])
    deleted = store.next_row(row, status="deleted")
    await store.write(deleted)
    return transfer(deleted)


async def handle_put_part(inp: BundlePutPartInput) -> Transfer:
    actor = _admin()
    await _require_rollout()
    try:
        data = base64.b64decode(inp.data_b64, validate=True)
    except binascii.Error as e:
        raise ValidationError(f"data_b64 is not base64: {e}") from None
    if not data or len(data) > BUNDLE_PART_BYTES:
        raise ValidationError(f"a part holds 1 to {BUNDLE_PART_BYTES} bytes, not {len(data)}")
    if not inp.transfer_id:
        if inp.seq != 0:
            raise ValidationError("a new upload starts at part 0")
        row = store.new_row("upload", "receiving", actor, settings.instance_bundle_retention_hours)
        await store.write(row)  # first: the parts of an upload are found through its row
    else:
        row = await _get(inp.transfer_id)
        if row["kind"] != "upload" or row["status"] != "receiving":
            raise PreconditionFailedError(
                f"transfer {inp.transfer_id} is a {row['status']} {row['kind']}, "
                "not an upload taking parts"
            )
        if inp.seq > row["parts"]:
            raise ValidationError(f"part {inp.seq} skips part {row['parts']}")
    await store.put_part(row["id"], inp.seq, data, row["expires_at"])
    # The last part queues the upload for the worker's check, once every part is stored.
    last = {"status": "queued", "sha256": inp.sha256} if inp.last else {}
    row = store.next_row(row, parts=max(int(row["parts"]), inp.seq + 1), **last)
    await store.write(row)
    return transfer(row)


async def handle_get_part(inp: BundleGetPartInput) -> BundlePart:
    _admin()
    row = await _stored(inp.transfer_id)
    if inp.seq >= row["parts"]:
        raise NotFoundError(f"transfer {inp.transfer_id} has parts 0 to {row['parts'] - 1}")
    await refuse_erased(row)
    data = await store.part(row["id"], inp.seq)
    return BundlePart(
        transfer_id=row["id"],
        seq=inp.seq,
        parts=row["parts"],
        data_b64=base64.b64encode(data).decode("ascii"),
    )

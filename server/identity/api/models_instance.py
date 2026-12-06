"""Wire models of the `instance.*` operations: exports, uploads and imports of whole orgs
that a platform admin runs on the server (docs/operations/consolidation.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

# The largest part of a bundle one call carries, before base64.
BUNDLE_PART_BYTES = 4 * 1024 * 1024

TransferKind = Literal["export", "upload", "import"]
TransferStatus = Literal["receiving", "queued", "running", "ready", "done", "failed", "deleted"]


class Transfer(BaseModel):
    id: str
    # `export`: the server writes a bundle of `orgs`; `upload`: a bundle sent in parts;
    # `import`: a stored bundle (`bundle_id`) planned, and written with `apply`, here.
    kind: TransferKind
    # `receiving` (an upload taking parts), `queued`, `running`, `ready` (a bundle is
    # stored: download it or import it), `done` (an import ran), `failed`, `deleted`.
    status: TransferStatus
    # The platform admin who asked for it; an import writes as them.
    requested_by: str
    # The orgs the bundle carries (an import: its bundle's).
    orgs: list[str]
    # The namespaces an export selected; empty selects every namespace of `orgs`.
    namespaces: list[str]
    # An import's bundle: the id of the export or upload that stored it.
    bundle_id: str
    # An import's map file (YAML): how source orgs, namespaces and subjects land.
    map_yaml: str
    # An import that writes once its plan is `expect_plan`; false only plans.
    apply: bool
    expect_plan: str
    # The stored bundle's parts, bytes and SHA-256 of its tar, once `ready`.
    parts: int
    size: int
    sha256: str
    # What it did: an export's or upload's manifest summary, an import's plan lines,
    # digest and, once written, its receipt.
    result: dict[str, Any]
    # Why it failed.
    error: str
    attempts: int
    created_at: datetime
    updated_at: datetime
    # When the stored bundle expires.
    expires_at: datetime


class InstanceExportInput(BaseModel):
    # The orgs to export, whole.
    orgs: list[str] = Field(min_length=1, max_length=100)
    # Only these namespaces of `orgs` carry content; unset carries every one.
    namespaces: list[str] | None = Field(default=None, max_length=10000)


class InstanceImportInput(BaseModel):
    # The export or upload whose stored bundle to import.
    bundle_id: str = Field(min_length=1, max_length=64)
    # The map file (YAML) the plan follows; empty lands every source name as it is.
    map_yaml: str = Field(default="", max_length=1_000_000)
    # Write the plan; false (the default) only plans, and the result names its digest.
    apply: bool = False
    # The digest of the plan reviewed; an apply is refused when the plan is another.
    expect_plan: str = Field(default="", max_length=128)


class TransferGetInput(BaseModel):
    transfer_id: str = Field(min_length=1, max_length=64)


class TransferListInput(BaseModel):
    # At most this many transfers, newest first; 1 to 200.
    limit: int = Field(default=50, ge=1, le=200)


class TransferListOutput(BaseModel):
    transfers: list[Transfer]


class TransferDeleteInput(BaseModel):
    transfer_id: str = Field(min_length=1, max_length=64)


class BundlePutPartInput(BaseModel):
    # The upload to add the part to; empty with `seq` 0 starts a new upload.
    transfer_id: str = Field(default="", max_length=64)
    # The part's number, from 0, one after another; a retried part sends the same bytes.
    seq: int = Field(ge=0, le=1_000_000)
    # The part's bytes, base64; at most 4 MiB before encoding.
    data_b64: str = Field(min_length=1, max_length=(BUNDLE_PART_BYTES // 3 + 1) * 4)
    # This is the last part: the server checks the bundle and stores it.
    last: bool = False
    # With `last`, optional: the SHA-256 (hex) of the whole tar, which the server checks.
    sha256: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")


class BundleGetPartInput(BaseModel):
    transfer_id: str = Field(min_length=1, max_length=64)
    seq: int = Field(ge=0, le=1_000_000)


class BundlePart(BaseModel):
    transfer_id: str
    seq: int
    # The bundle's part count: parts 0 to parts - 1 make its tar.
    parts: int
    # The part's bytes, base64.
    data_b64: str

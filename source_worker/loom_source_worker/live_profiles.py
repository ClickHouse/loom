"""The live profiles a companion runs mapped live operations from.

A live profile is one JSON file the operator mounts under `/etc/loom-source-worker/live/`.
It names the organizations it serves, the one origin every operation is sent to, over
HTTP or as tool calls of the protocol server at `mcp_path`, and the operations, written
as a read mapping writes its `live_ops`. It holds no secret: a `service` operation is
sent with the record `service_records` names for the caller's organization, or with the
token the worker mints from the client credentials its `credential` block names
(`client_credentials`), one token for every organization the profile names; a
`connected` or `obo` operation is sent with the person's own account on
`account_profile`, an approved profile of the companion's configuration whose endpoint
is at the same origin.

The profile's digest is the SHA-256 of its canonical JSON without `service_records`, so
an organization's record can be added without changing the digest the others approved.
A `credential` block names files and identifiers only, and the digest covers it.
Each operation is approved apart by the SHA-256 of its object as written
(`live_op_sha256`), which Loom computes over the same object.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import mapping_budget
from ._startup import read_file
from ._syntax import canonical, https_origin, link_origin, loads_once, visible_ascii
from .client_credentials import ClientCredentials
from .direct_backend import ApprovedProfile
from .mapping import V2_DEFAULTS, HttpCall, LiveOp, ToolCall
from .upstream_http import is_path

MAX_LIVE_PROFILES: Final = 64
# The bytes of one live profile file read at most.
_LIVE_PROFILE_BYTES: Final = 262_144

_Org = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class _LiveProfileFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    organizations: Annotated[tuple[_Org, ...], Field(min_length=1, max_length=256)]
    origin: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    transport: Literal["http", "mcp"]
    mcp_path: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    bearer_audience: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    account_profile: _Digest | None = None
    service_records: dict[_Org, UUID] = Field(default_factory=dict, max_length=256)
    credential: ClientCredentials | None = None
    live_ops: Annotated[tuple[dict[str, Any], ...], Field(min_length=1, max_length=32)]


@dataclass(frozen=True, repr=False)
class LiveOpEntry:
    op: LiveOp
    # The digest Loom approved the operation by: `live_op_sha256` of it as written.
    sha256: str
    # Each declared parameter's schema by name, compiled once for every call to check.
    validators: Mapping[str, Draft202012Validator]


@dataclass(frozen=True, repr=False)
class LiveProfile:
    digest: str
    organizations: frozenset[str]
    origin: str
    transport: Literal["http", "mcp"]
    mcp_path: str | None
    # The audience a `bearer` service record's token is for; None for `anonymous` ones.
    bearer_audience: str | None
    # The digest of the approved profile whose person accounts `connected` and `obo`
    # operations read with.
    account_profile: str | None
    service_records: Mapping[str, UUID]
    # The client credentials whose minted token `service` operations send in place of a
    # record; None for a profile that names service records.
    credential: ClientCredentials | None
    ops: Mapping[str, LiveOpEntry]


def live_op_sha256(raw_op: Mapping[str, Any]) -> str:
    """The digest of one operation as written: the SHA-256 of its canonical JSON, with
    no default filled in."""
    return hashlib.sha256(canonical(raw_op)).hexdigest()


def _op(raw_op: Any) -> LiveOp:
    """One operation, held to the read mapping's complexity budget as a version 2
    mapping's live operation is, then to the model."""
    mapping_budget.check(canonical({"version": 2, "live_ops": [raw_op]}), V2_DEFAULTS)
    return LiveOp.model_validate_json(canonical(raw_op))


def parse_live_profile(
    raw: bytes, approved: Mapping[str, ApprovedProfile], *, content_bytes: int
) -> LiveProfile:
    """The live profile `raw` holds. `approved` are the companion's approved profiles by
    digest, and `content_bytes` its bound on what one read admits. A file that is no
    live profile, or one these refuse, raises `ValueError` naming no value."""
    document = loads_once(raw)
    if not isinstance(document, dict):
        raise ValueError("a live profile is a JSON object")
    written = _LiveProfileFile.model_validate_json(raw)
    organizations = written.organizations
    if (
        len(set(organizations)) != len(organizations)
        or "*" in organizations
        or not all(visible_ascii(org, 255) for org in organizations)
    ):
        raise ValueError("a live profile names each organization once, and never every one")
    if not https_origin(written.origin):
        raise ValueError("a live profile's origin is written as https://host[:port]")
    path = written.mcp_path
    if (written.transport == "mcp") != (path is not None) or (
        path is not None and (not is_path(path) or "?" in path)
    ):
        raise ValueError("a protocol server's path at the origin comes with the mcp transport")
    # A `bearer` token is for an https audience at the origin it is sent to, as an
    # approved profile's is.
    if (
        written.bearer_audience is not None
        and link_origin(written.bearer_audience) != written.origin
    ):
        raise ValueError("a bearer audience is an https URL at the profile's origin")
    if not written.service_records.keys() <= set(organizations):
        raise ValueError("a service record serves one of the profile's organizations")
    # A `bearer_audience` is the audience of `bearer` service records.
    records = {"service_records", "bearer_audience"} & written.model_fields_set
    if written.credential is not None and records:
        raise ValueError("a profile with a credential block names no service records or audience")
    account = None if written.account_profile is None else approved.get(written.account_profile)
    if written.account_profile is not None and (
        account is None or link_origin(account.config.endpoint) != written.origin
    ):
        raise ValueError("an account profile is approved and at the profile's origin")
    shape = ToolCall if written.transport == "mcp" else HttpCall
    ops: dict[str, LiveOpEntry] = {}
    for raw_op in document["live_ops"]:
        op = _op(raw_op)
        if op.name in ops or not isinstance(op.call, shape):
            raise ValueError("each operation is named once and sent over the profile's transport")
        if isinstance(op.call, HttpCall) and any(part in (".", "..") for part in op.call.path):
            raise ValueError("a fixed path part is no step up")
        if op.max_result_bytes > content_bytes:
            raise ValueError("an operation admits no more than a read")
        if op.credential_mode in ("connected", "obo") and account is None:
            raise ValueError("a person's operation reads through an account profile")
        validators = {
            name: Draft202012Validator(schema)
            for name, schema in op.parameters["properties"].items()
        }
        ops[op.name] = LiveOpEntry(op, live_op_sha256(raw_op), MappingProxyType(validators))
    hashed = {key: value for key, value in document.items() if key != "service_records"}
    return LiveProfile(
        digest=hashlib.sha256(canonical(hashed)).hexdigest(),
        organizations=frozenset(organizations),
        origin=written.origin,
        transport=written.transport,
        mcp_path=path,
        bearer_audience=written.bearer_audience,
        account_profile=written.account_profile,
        service_records=MappingProxyType(dict(written.service_records)),
        credential=written.credential,
        ops=MappingProxyType(ops),
    )


def load_live_profiles(
    directory: Path, approved: Mapping[str, ApprovedProfile], *, content_bytes: int
) -> dict[str, LiveProfile]:
    """The live profiles of `directory`, one a `*.json` file, by digest. A directory
    that cannot be listed raises `OSError`; a file that is no live profile, two files of
    one profile and more than `MAX_LIVE_PROFILES` raise `ValueError` or `OSError`."""
    # `os.listdir` raises for a path that is absent, no directory or not readable.
    names = sorted(name for name in os.listdir(directory) if name.endswith(".json"))
    if len(names) > MAX_LIVE_PROFILES:
        raise ValueError("more live profiles than a companion runs")
    profiles: dict[str, LiveProfile] = {}
    for name in names:
        raw = read_file(directory / name, _LIVE_PROFILE_BYTES)
        profile = parse_live_profile(raw, approved, content_bytes=content_bytes)
        if profile.digest in profiles:
            raise ValueError("a live profile is mounted once")
        profiles[profile.digest] = profile
    return profiles

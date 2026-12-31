"""Live profiles: what one file must hold to load, its digest, which leaves the service
records out, holds the service headers' names alone and covers a credential block, and
the digest of each operation, which Loom computes the same way."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from live_fakes import ACCOUNT_AUDIENCE, ORG, http_op
from loom_source_worker import live_profiles
from loom_source_worker.client_credentials import ClientCredentials
from loom_source_worker.direct_backend import ApprovedProfile
from loom_source_worker.live_profiles import (
    live_op_sha256,
    load_live_profiles,
    parse_live_profile,
)
from loom_source_worker.mapping_budget import MappingRefused
from loom_source_worker.mcp_client import MCPSourceConfig
from mapped_fakes import ORIGIN, PATH, tool_call

# The digest vector Loom's own tests read too.
_VECTOR = Path(__file__).parent / "fixtures" / "live_op_digest.json"
_ACCOUNTS = ApprovedProfile(
    MCPSourceConfig(endpoint=ACCOUNT_AUDIENCE, bearer_audience=ACCOUNT_AUDIENCE), (ORG,)
)
_ELSEWHERE = ApprovedProfile(
    MCPSourceConfig(
        endpoint="https://other.example.com/mcp", bearer_audience="https://other.example.com/mcp"
    ),
    (ORG,),
)
_APPROVED = {_ACCOUNTS.digest: _ACCOUNTS, _ELSEWHERE.digest: _ELSEWHERE}
# A credential block: it names a file, which loading a profile does not read.
_CREDENTIAL = {
    "kind": "client_secret",
    "token_url": "https://login.example.com/oauth2/token",
    "client_id": "acme-status-reader",
    "secret_file": "/run/loom-source-worker/credentials/status-client-secret",
}


def _tool_op(**keys: Any) -> dict[str, Any]:
    op: dict[str, Any] = {
        "name": "get_status",
        "description": "The state of one service.",
        "call": tool_call("get_status", service={"$param": "service"}),
        "parameters": {
            "type": "object",
            "properties": {"service": {"type": "string", "maxLength": 64}},
            "required": ["service"],
            "additionalProperties": False,
        },
        "golden": {"service": "api"},
    }
    return op | keys


def _document(**keys: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "organizations": [ORG, "globex"],
        "origin": ORIGIN,
        "transport": "http",
        "account_profile": _ACCOUNTS.digest,
        "service_records": {ORG: str(uuid4())},
        "live_ops": [http_op()],
    }
    return document | keys


def _parse(document: dict[str, Any], content_bytes: int = 2_000_000) -> Any:
    return parse_live_profile(json.dumps(document).encode(), _APPROVED, content_bytes=content_bytes)


def test_a_profile_loads_its_operations_with_the_digest_each_was_written_with() -> None:
    profile = _parse(_document())
    assert profile.organizations == {ORG, "globex"}
    assert (profile.origin, profile.transport, profile.mcp_path) == (ORIGIN, "http", None)
    entry = profile.ops["get_item"]
    assert entry.op.kind == "get" and entry.sha256 == live_op_sha256(http_op())
    # Each declared parameter's schema, compiled when the profile loads.
    assert entry.validators.keys() == {"id"}
    assert entry.validators["id"].is_valid("one") and not entry.validators["id"].is_valid(1)
    mcp = _parse(_document(transport="mcp", mcp_path=PATH, live_ops=[_tool_op()]))
    assert mcp.mcp_path == PATH and mcp.ops["get_status"].op.credential_mode == "service"


def test_the_digest_leaves_out_the_service_records_and_holds_everything_else() -> None:
    document = _document()
    digest = _parse(document).digest
    assert _parse(document | {"service_records": {}}).digest == digest
    assert _parse(document | {"service_records": {"globex": str(uuid4())}}).digest == digest
    for changed in (
        {"organizations": [ORG]},
        {"account_profile": None},
        {"live_ops": [http_op(max_rows=5)]},
    ):
        assert _parse(document | changed).digest != digest, changed


def test_an_operations_digest_is_the_vector_loom_computes() -> None:
    vector = json.loads(_VECTOR.read_text())
    assert live_op_sha256(vector["op"]) == vector["sha256"]
    profile = _parse(_document(live_ops=[vector["op"]]))
    assert profile.ops["service_status"].sha256 == vector["sha256"]
    spelled = json.loads(json.dumps(vector["op"], indent=4, sort_keys=False))
    assert live_op_sha256(spelled) == vector["sha256"]
    with_default = copy.deepcopy(vector["op"]) | {"credential_mode": "service"}
    assert live_op_sha256(with_default) != vector["sha256"]


_ONCE = "each organization once"
_SHAPE = "sent over the profile's transport"
_READS = "an HTTP request's result is text for a text call"


@pytest.mark.parametrize(
    ("changed", "refusal"),
    [
        ({"organizations": [ORG, ORG]}, _ONCE),
        ({"organizations": [ORG, "*"]}, _ONCE),
        ({"organizations": [ORG, "acmé"]}, _ONCE),
        ({"organizations": []}, "at least 1"),
        ({"origin": "http://pages.example.com"}, "origin is written as"),
        ({"origin": "https://pages.example.com/api"}, "origin is written as"),
        ({"transport": "mcp"}, "protocol server's path"),
        ({"mcp_path": PATH}, "protocol server's path"),
        ({"bearer_audience": "an audience"}, "bearer audience"),
        ({"bearer_audience": "http://pages.example.com/api"}, "bearer audience"),
        ({"bearer_audience": "https://other.example.com/api"}, "bearer audience"),
        ({"service_records": {"initech": str(uuid4())}}, "service record serves"),
        ({"account_profile": "f" * 64}, "account profile is approved"),
        ({"account_profile": _ELSEWHERE.digest}, "account profile is approved"),
        ({"live_ops": []}, "at least 1"),
        ({"live_ops": [http_op(), http_op()]}, _SHAPE),
        ({"live_ops": [_tool_op()]}, _SHAPE),
        ({"live_ops": [http_op(call={"path": ["v1", "..", {"$param": "id"}]})]}, "step up"),
        ({"live_ops": [http_op(max_result_bytes=2_000_001)]}, "no more than a read"),
        # A structured operation whose request reads text: no answer holds JSON to read.
        ({"live_ops": [http_op(call={**http_op()["call"], "result": "text"})]}, _READS),
        ({"region": "west"}, "Extra inputs"),
    ],
    ids=lambda value: ",".join(value) if isinstance(value, dict) else "",
)
def test_a_profile_these_do_not_admit_is_refused(changed: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValueError, match=refusal):
        _parse(_document(**changed))


@pytest.mark.parametrize(
    "keys",
    [
        {"transport": "mcp", "mcp_path": PATH, "live_ops": [http_op()]},
        {"transport": "mcp", "mcp_path": "/mcp?session=1", "live_ops": [_tool_op()]},
        {"transport": "mcp", "mcp_path": "/a/../mcp", "live_ops": [_tool_op()]},
        {"transport": "mcp", "live_ops": [_tool_op()]},
    ],
)
def test_a_protocol_server_profile_names_its_path_and_calls_tools(keys: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _parse(_document(**keys))


def _with_credential(**keys: Any) -> dict[str, Any]:
    """A profile whose service operations send the token its credential block mints."""
    document = _document(credential=_CREDENTIAL)
    del document["service_records"]
    return document | keys


def test_a_credential_block_stands_in_place_of_service_records_and_moves_the_digest() -> None:
    """Fails when a credential block is not loaded, or the digest leaves it out, so a
    profile could change whose token it sends under a digest Loom approved."""
    profile = _parse(_with_credential())
    assert profile.credential == ClientCredentials(**_CREDENTIAL)
    assert profile.service_records == {} and profile.bearer_audience is None
    assert _parse(_document()).credential is None
    other = _with_credential(credential=_CREDENTIAL | {"client_id": "acme-other-reader"})
    assert _parse(other).digest != profile.digest


@pytest.mark.parametrize(
    "keys",
    [
        {"service_records": {ORG: str(uuid4())}},
        {"service_records": {}},
        {"bearer_audience": f"{ORIGIN}/api"},
    ],
    ids=["records", "no-records", "audience"],
)
def test_a_profile_naming_a_credential_block_and_service_records_is_refused(
    keys: dict[str, Any],
) -> None:
    """Fails when a profile names both a credential block and service records or their
    bearer audience, which would leave whose credential a call sends to the order of
    the code."""
    with pytest.raises(ValueError, match="credential block names no service records"):
        _parse(_with_credential(**keys))


def _with_headers(**keys: Any) -> dict[str, Any]:
    """A profile whose service operations send two headers, each holding the token of
    its own `bearer` record for the organization, in place of a bearer token."""
    document = _document(
        bearer_audience=f"{ORIGIN}/api",
        service_headers={name: {ORG: str(uuid4())} for name in ("X-Api-Key", "X-App-Key")},
    )
    del document["service_records"]
    return document | keys


def test_service_headers_load_and_the_digest_holds_their_names_alone() -> None:
    """Fails when a profile's service headers are not loaded, or its digest covers their
    records, so a record for one more organization would change the digest the others
    approved, or leaves their names out, so a header could be renamed under it."""
    document = _with_headers()
    profile = _parse(document)
    written = document["service_headers"]
    assert profile.service_headers == {
        name: {ORG: UUID(records[ORG])} for name, records in written.items()
    }
    assert profile.service_records == {} and profile.credential is None
    more = {name: records | {"globex": str(uuid4())} for name, records in written.items()}
    assert _parse(document | {"service_headers": more}).digest == profile.digest
    reordered = dict(reversed(written.items()))
    assert _parse(document | {"service_headers": reordered}).digest == profile.digest
    renamed = {
        "X-Key" if name == "X-App-Key" else name: records for name, records in written.items()
    }
    assert _parse(document | {"service_headers": renamed}).digest != profile.digest


_TAKEN = "names no header a request sets"


@pytest.mark.parametrize(
    ("headers", "refusal"),
    [
        ({"Authorization": {}}, _TAKEN),
        ({"proxy-authorization": {}}, _TAKEN),
        ({"Cookie": {}}, _TAKEN),
        ({"HOST": {}}, _TAKEN),
        ({"Accept": {}}, _TAKEN),
        ({"Content-Type": {}}, _TAKEN),
        ({"Mcp-Session-Id": {}}, _TAKEN),
        ({"X-Api-Key": {}, "x-api-key": {}}, "named once"),
        ({"X Api Key": {}}, "should match pattern"),
        ({}, "at least 1"),
        ({f"X-Key-{n}": {} for n in range(5)}, "at most 4"),
        ({"X-Api-Key": {"initech": str(uuid4())}}, "service record serves"),
    ],
    ids=[
        "authorization",
        "proxy-authorization",
        "cookie",
        "host",
        "accept",
        "content-type",
        "session-id",
        "twice",
        "space",
        "none",
        "five",
        "other-org",
    ],
)
def test_service_headers_these_do_not_admit_are_refused(
    headers: dict[str, Any], refusal: str
) -> None:
    """Fails when a service header can take a credential header's name or one a request
    sets itself, which its token would replace or be replaced by, or is named twice."""
    with pytest.raises(ValueError, match=refusal):
        _parse(_with_headers(service_headers=headers))


def test_a_service_header_an_operations_call_names_is_refused() -> None:
    """Fails when a profile loads whose service header an operation's call also sends as
    fixed text, in any spelling, leaving which one the upstream reads to the order of
    the code."""
    call = {**http_op()["call"], "headers": {"X-Tenant": "docs"}}
    document = _with_headers(live_ops=[http_op(call=call)])
    assert _parse(document).ops["get_item"].op.call.headers == {"X-Tenant": "docs"}
    with pytest.raises(ValueError, match=_TAKEN):
        _parse(document | {"service_headers": {"x-tenant": {ORG: str(uuid4())}}})


def _without(document: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in document.items() if name != key}


@pytest.mark.parametrize(
    ("document", "refusal"),
    [
        (_with_headers(service_records={ORG: str(uuid4())}), "no service records"),
        (_with_headers(service_records={}), "no service records"),
        (_without(_with_headers(), "bearer_audience"), "names their bearer audience"),
        (
            _without(_with_headers(credential=_CREDENTIAL), "bearer_audience"),
            "credential block names no service records, headers",
        ),
    ],
    ids=["records", "no-records", "no-audience", "credential-block"],
)
def test_service_headers_beside_another_service_credential_are_refused(
    document: dict[str, Any], refusal: str
) -> None:
    """Fails when a profile names service headers and service records or a credential
    block, which would leave whose credential a call sends to the order of the code, or
    no bearer audience for their records."""
    with pytest.raises(ValueError, match=refusal):
        _parse(document)


def test_a_credential_block_with_a_secret_in_it_is_refused_naming_no_value() -> None:
    """Fails when a live profile's credential block takes a secret inline, which its
    printed digest would then cover, or the refusal repeats the value."""
    secret = "s3cret-status-client-value"
    with pytest.raises(ValueError) as refused:
        _parse(_with_credential(credential=_CREDENTIAL | {"client_secret": secret}))
    assert secret not in str(refused.value) and secret not in repr(refused.value)


def test_a_persons_operation_needs_the_account_profile() -> None:
    connected = http_op(credential_mode="connected")
    assert _parse(_document(live_ops=[connected])).account_profile == _ACCOUNTS.digest
    with pytest.raises(ValueError, match="account profile"):
        _parse(_document(account_profile=None, live_ops=[connected]))


def test_an_operation_is_held_to_the_mappings_complexity_budget() -> None:
    loose = http_op(parameters={"type": "object", "properties": {"id": {"type": "string"}}})
    with pytest.raises(MappingRefused):
        _parse(_document(live_ops=[loose]))


def test_a_key_written_twice_is_refused() -> None:
    raw = json.dumps(_document()).encode()
    twice = raw.replace(b'"transport": "http"', b'"transport": "http", "transport": "mcp"')
    with pytest.raises(ValueError):
        parse_live_profile(twice, _APPROVED, content_bytes=2_000_000)


def _write(directory: Path, name: str, document: dict[str, Any]) -> None:
    (directory / name).write_text(json.dumps(document))


def test_a_directory_loads_each_profile_by_its_digest(tmp_path: Path) -> None:
    _write(tmp_path, "pages.json", _document())
    _write(tmp_path, "status.json", _document(organizations=["globex"], service_records={}))
    (tmp_path / "notes.txt").write_text("not a profile")
    profiles = load_live_profiles(tmp_path, _APPROVED, content_bytes=2_000_000)
    assert {profile.organizations for profile in profiles.values()} == {
        frozenset({ORG, "globex"}),
        frozenset({"globex"}),
    }
    assert all(digest == profile.digest for digest, profile in profiles.items())


def test_a_directory_refuses_a_profile_twice_too_many_or_one_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "a.json", _document())
    _write(tmp_path, "b.json", _document(service_records={}))
    with pytest.raises(ValueError, match="mounted once"):
        load_live_profiles(tmp_path, _APPROVED, content_bytes=2_000_000)
    os.remove(tmp_path / "b.json")
    monkeypatch.setattr(live_profiles, "MAX_LIVE_PROFILES", 0)
    with pytest.raises(ValueError, match="more live profiles"):
        load_live_profiles(tmp_path, _APPROVED, content_bytes=2_000_000)
    monkeypatch.undo()
    (tmp_path / "a.json").write_text("")
    with pytest.raises(OSError):
        load_live_profiles(tmp_path, _APPROVED, content_bytes=2_000_000)
    with pytest.raises(OSError):
        load_live_profiles(tmp_path / "absent", _APPROVED, content_bytes=2_000_000)

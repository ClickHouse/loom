"""What the audit rows of the org's identity ops and of a live source's removal record:
the configuration the call named, in clear; the call's outcome; never a secret, and a
person or an address only as a digest. `loom.audit_log` outlives an erasure."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel

from server.identity.api.models_aliases import AliasAddOutput, AliasRemoveOutput, PersonAlias
from server.identity.api.models_org_domains import OrgDomainRemoveOutput, OrgDomainVerifyOutput
from server.identity.api.models_org_issuers import (
    OrgIssuer,
    OrgIssuersDeleteOutput,
    OrgIssuersOutput,
)
from server.identity.api.models_org_scim import OrgScimIssueOutput, OrgScimRevokeOutput
from server.identity.api.models_org_sso import (
    OrgSsoConnection,
    OrgSsoDeleteInput,
    OrgSsoDeleteOutput,
    OrgSsoSetOutput,
)
from server.live.api.models_sources import LiveSourceRemoveOutput
from server.observability import audit
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import post_rows

ISSUER = "https://tokens.acme.example/users"
JWKS = f"{ISSUER}/.well-known/jwks.json"
IDP = "https://idp.acme.example"
CLIENT = "loom-acme"
CONNECTION = "0b0e5d0e-58a5-4bb3-9a55-0d5b1c5f6f10"
TOKEN_ID = "ab" * 32
SECRET = "s3cret-value-never-audited"
PERSON = "robin.person"
ADDRESS = "robin@other.example"
VERIFIED_AT = "2030-01-02T03:04:05+00:00"

# What a row says of the call's outcome: one of these keys, named as the op's answer names it.
OUTCOME = {"changed", "created", "deleted", "removed", "revoked", "verified_at"}

# The audited ops of the `org` and `person` groups whose row records no outcome: no case
# below covers them, and their answer holds no field named in `OUTCOME`. An op leaves the
# list when its row records one.
NO_OUTCOME = {
    "org.admin.add",
    "org.admin.remove",
    "org.create",
    "org.delete",
    "org.scim.issue",
    "org.set_model_calls",
    "org.set_retention",
    "org.update",
}


# What a case sends: the op's input as a call's fields, or as its handler left it.
Sent = dict[str, Any] | BaseModel


def _subject(name: str, sent: Sent, answer: Any) -> dict[str, Any]:
    """The subject the transport writes for a call of `name`, as the row stores it: the
    input validated (or as its handler left it), the answer dumped as the wire carries it."""
    op = OPERATIONS_BY_NAME[name]
    assert op.audit
    asked = sent if isinstance(sent, BaseModel) else op.input_model(**sent)
    body = answer.model_dump(mode="json") if isinstance(answer, BaseModel) else answer
    subject = post_rows._audit_subject(op, asked, body)
    stored: dict[str, Any] = json.loads(json.dumps(subject, sort_keys=True))
    return stored


def _cut(whole: str, text: str | None = None) -> dict[str, Any]:
    """What a row holds of a value it does not keep whole: the part it names, cut to the
    bound, and the digest of the whole."""
    kept = whole if text is None else text
    if len(kept) > audit.NAMED_CHARS:
        kept = kept[: audit.NAMED_CHARS - 1] + "…"
    return {"text": kept, **audit.digest(whole)}


def _deleting(issuer: str, client_id: str) -> OrgSsoDeleteInput:
    """A delete's input as its handler leaves it once the store removed the connection."""
    asked = OrgSsoDeleteInput(org="acme", connection_id=CONNECTION)
    asked._removed = (issuer, client_id)
    return asked


def _issuers(**written: Any) -> OrgIssuersOutput:
    """The org's issuers as a set answers them: another one, then the one the call wrote."""
    fields = {"issuer": ISSUER, "jwks_url": JWKS, "audiences": ["api", "loom"], "enabled": True}
    other = fields | {"issuer": f"{ISSUER}/staff", "jwks_url": f"{JWKS}?staff", "version": 7}
    return OrgIssuersOutput(
        org="acme",
        issuers=[OrgIssuer(**other), OrgIssuer(**fields | written)],
        takes_effect_within_s=30.0,
    )


def _connection(**written: Any) -> OrgSsoConnection:
    fields = {
        "connection_id": CONNECTION,
        "issuer": IDP,
        "client_id": CLIENT,
        "email_domains": ["acme.example"],
        "jit_role": "writer",
        "admin_group": "loom-admins",
        "enabled": True,
        "version": 1,
        "serving": True,
        "not_serving_reason": "",
    }
    return OrgSsoConnection(**fields | written)


def _connections(connection: OrgSsoConnection) -> OrgSsoSetOutput:
    return OrgSsoSetOutput(
        org="acme",
        connections=[connection],
        takes_effect_within_s=30.0,
        connection_id=CONNECTION,
    )


def _alias(changed: bool) -> AliasAddOutput:
    alias = PersonAlias(alias_id="al-1", address=ADDRESS, state="pending", origin="admin")
    return AliasAddOutput(person=PERSON, alias=alias, changed=changed)


def _removal(*, removed: bool, dry_run: bool, operations: int) -> LiveSourceRemoveOutput:
    return LiveSourceRemoveOutput(
        removed=removed, dry_run=dry_run, name="events", operations=operations, summary="said"
    )


_ISSUER_ROW = {"org": "acme", "issuer": ISSUER, "jwks_url": JWKS, "audiences": ["api", "loom"]}
_PERSON_ROW = {"org": "acme", "person": audit.digest(PERSON), "address": audit.digest(ADDRESS)}
_SOURCE = {"org": "acme", "namespace": "team", "name": "events"}
_ALIAS = {"org": "acme", "person": PERSON, "address": ADDRESS}
# A key URL with a credential in its userinfo and in its query, and what the row names of it.
KEYED_JWKS = f"https://reader:{SECRET}@keys.acme.example/jwks.json?subscription-key={SECRET}"
_KEYED_ROW = {"jwks_url": _cut(KEYED_JWKS, "https://keys.acme.example/jwks.json")}
# Entries of a connection's email domains as the handler stores them: two domains, an
# address and text that is no domain.
LISTED = ["acme.example", "bücher.example", ADDRESS, "d" * 300]
_LISTED_ROW = ["acme.example", "xn--bcher-kva.example", audit.digest(ADDRESS)]
_LISTED_ROW.append(audit.digest("d" * 300))

# One row per call: the op, what was sent, the answer and the subject its row stores.
CASES = [
    pytest.param(
        "org.issuers.set",
        {
            "org": "acme",
            "issuer": ISSUER,
            "jwks_url": JWKS,
            "audiences": ["loom", "api"],
            "required_claims": {"azp": SECRET},
        },
        _issuers(version=1, required_claims={"azp": SECRET}),
        _ISSUER_ROW | {"enabled": True, "version": 1, "created": True, "required_claims": ["azp"]},
        id="an issuer created",
    ),
    pytest.param(
        "org.issuers.set",
        {"org": "acme", "issuer": ISSUER, "enabled": False},
        _issuers(version=4, enabled=False),
        _ISSUER_ROW | {"enabled": False, "version": 4, "created": False, "required_claims": None},
        id="an issuer changed, naming what it kept",
    ),
    pytest.param(
        "org.issuers.set",
        {"org": "acme", "issuer": ISSUER, "jwks_url": KEYED_JWKS},
        _issuers(version=2, jwks_url=KEYED_JWKS),
        _ISSUER_ROW
        | _KEYED_ROW
        | {"enabled": True, "version": 2, "created": False, "required_claims": None},
        id="a key URL that holds a credential",
    ),
    pytest.param(
        "org.issuers.delete",
        {"org": "acme", "issuer": ISSUER},
        OrgIssuersDeleteOutput(deleted=True, takes_effect_within_s=30.0),
        {"org": "acme", "issuer": ISSUER, "deleted": True},
        id="an issuer deleted",
    ),
    pytest.param(
        "org.issuers.delete",
        {"org": "acme", "issuer": ISSUER},
        OrgIssuersDeleteOutput(deleted=False, takes_effect_within_s=30.0),
        {"org": "acme", "issuer": ISSUER, "deleted": False},
        id="no issuer to delete",
    ),
    pytest.param(
        "org.sso.set",
        {
            "org": "acme",
            "issuer": IDP,
            "client_id": CLIENT,
            "client_secret": SECRET,
            "admin_group": "loom-admins",
        },
        _connections(_connection()),
        _connection().model_dump(mode="json") | {"secret_changed": True, "created": True},
        id="a connection created",
    ),
    pytest.param(
        "org.sso.set",
        {"org": "acme", "connection_id": CONNECTION, "enabled": False},
        _connections(_connection(enabled=False, serving=False, version=2)),
        _connection(enabled=False, serving=False, version=2).model_dump(mode="json")
        | {"secret_changed": False, "created": False},
        id="a connection changed",
    ),
    pytest.param(
        "org.sso.set",
        {"org": "acme", "connection_id": CONNECTION, "email_domains": LISTED},
        _connections(_connection(email_domains=LISTED, version=3)),
        _connection(version=3).model_dump(mode="json")
        | {"email_domains": _LISTED_ROW, "secret_changed": False, "created": False},
        id="email domains, and entries that are none",
    ),
    pytest.param(
        "org.sso.delete",
        _deleting(f"https://reader:{SECRET}@idp.acme.example", CLIENT),
        OrgSsoDeleteOutput(deleted=True, takes_effect_within_s=30.0),
        {"org": "acme", "connection_id": CONNECTION, "deleted": True, "client_id": CLIENT}
        | {"issuer": _cut(f"https://reader:{SECRET}@idp.acme.example", IDP)},
        id="a connection deleted",
    ),
    pytest.param(
        "org.sso.delete",
        {"org": "acme", "connection_id": CONNECTION},
        OrgSsoDeleteOutput(deleted=False, takes_effect_within_s=30.0),
        {"org": "acme", "connection_id": CONNECTION, "deleted": False},
        id="no connection to delete",
    ),
    pytest.param(
        "org.domain.verify",
        {"org": "acme", "domain": " Example.COM. "},
        OrgDomainVerifyOutput(org="acme", domain="example.com", verified_at=VERIFIED_AT),
        {"org": "acme", "domain": "example.com", "verified_at": VERIFIED_AT},
        id="a domain verified, named as stored",
    ),
    pytest.param(
        "org.domain.remove",
        {"org": "acme", "domain": "Example.com"},
        OrgDomainRemoveOutput(org="acme", domain="example.com", removed=True),
        {"org": "acme", "domain": "example.com", "removed": True},
        id="a domain removed",
    ),
    pytest.param(
        "org.domain.remove",
        {"org": "acme", "domain": "example.com"},
        OrgDomainRemoveOutput(org="acme", domain="example.com", removed=False),
        {"org": "acme", "domain": "example.com", "removed": False},
        id="no domain to remove",
    ),
    pytest.param(
        "person.alias_add", _ALIAS, _alias(True), _PERSON_ROW | {"changed": True}, id="an alias"
    ),
    pytest.param(
        "person.alias_add",
        _ALIAS,
        _alias(False),
        _PERSON_ROW | {"changed": False},
        id="an alias the person held",
    ),
    pytest.param(
        "person.alias_remove",
        _ALIAS | {"address": ADDRESS.title()},
        AliasRemoveOutput(removed=True),
        _PERSON_ROW | {"removed": True},
        id="an alias removed under another spelling of its address",
    ),
    pytest.param(
        "person.alias_remove",
        _ALIAS,
        AliasRemoveOutput(removed=False),
        _PERSON_ROW | {"removed": False},
        id="no alias to remove",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE | {"apply": True},
        _removal(removed=True, dry_run=False, operations=2),
        _SOURCE | {"removed": True, "dry_run": False, "operations": 2},
        id="a source removed",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE | {"apply": True},
        _removal(removed=False, dry_run=False, operations=0),
        _SOURCE | {"removed": False, "dry_run": False, "operations": 0},
        id="no source to remove",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE,
        _removal(removed=True, dry_run=True, operations=2),
        _SOURCE | {"removed": True, "dry_run": True, "operations": 2},
        id="a removal's dry run",
    ),
    pytest.param(
        "org.scim.revoke",
        {"org": "acme", "token_id": TOKEN_ID},
        OrgScimRevokeOutput(revoked=1),
        {"org": "acme", "token_id": TOKEN_ID, "revoked": 1},
        id="a token revoked",
    ),
    pytest.param(
        "org.scim.revoke",
        {"org": "acme", "token_id": ""},
        OrgScimRevokeOutput(revoked=0),
        {"org": "acme", "token_id": "", "revoked": 0},
        id="no token to revoke",
    ),
]


@pytest.mark.parametrize(("name", "sent", "answer", "stored"), CASES)
def test_a_row_names_what_the_call_changed_and_its_outcome(
    name: str, sent: Sent, answer: BaseModel, stored: dict[str, Any]
) -> None:
    assert _subject(name, sent, answer) == stored


@pytest.mark.parametrize(("name", "sent", "answer", "stored"), CASES)
def test_no_row_holds_a_secret_a_person_or_an_address_in_clear(
    name: str, sent: Sent, answer: BaseModel, stored: dict[str, Any]
) -> None:
    text = json.dumps(_subject(name, sent, answer)).lower()
    assert not [held for held in (SECRET, PERSON, ADDRESS) if held.lower() in text]


def test_an_issuer_the_answer_does_not_list_is_named_as_sent_without_its_credential() -> None:
    sent = {"org": "acme", "issuer": ISSUER, "jwks_url": KEYED_JWKS, "audiences": ["loom"]}
    unlisted = OrgIssuersOutput(org="acme", issuers=[], takes_effect_within_s=30.0)
    for answer in (unlisted, None):
        stored = _subject("org.issuers.set", sent, answer)
        assert stored == {"org": "acme", "issuer": ISSUER, "audiences": ["loom"]} | _KEYED_ROW | {
            "enabled": None,
            "required_claims": None,
        }
        assert SECRET not in json.dumps(stored)


def test_a_row_holds_no_token_and_no_source_credential() -> None:
    issued = OrgScimIssueOutput(
        org="acme", token=SECRET, token_id=TOKEN_ID, scim_url="https://acme.loom.example/scim/v2"
    )
    assert _subject("org.scim.issue", {"org": "acme"}, issued) == {
        "org": "acme",
        "token_id": TOKEN_ID,
    }
    rotated = {"source_id": "s-1", "engine": "clickhouse", "generation": 2, "check_state": "ok"}
    stored = _subject("live.source.rotate", _SOURCE | {"credential": SECRET}, rotated)
    assert stored == _SOURCE | rotated


@pytest.mark.parametrize(("name", "sent", "answer", "stored"), CASES)
@pytest.mark.parametrize("unread", [None, {}])
def test_a_row_is_written_for_an_answer_that_cannot_be_read(
    name: str, sent: Sent, answer: BaseModel, stored: dict[str, Any], unread: Any
) -> None:
    # The transport stores `{}` for a subject that raised.
    assert _subject(name, sent, unread)


def test_a_value_past_the_bound_is_its_beginning_and_the_digest_of_the_whole() -> None:
    long_issuer = "https://tokens.acme.example/" + "a" * 900
    long_url = "https://tokens.acme.example/" + "k" * 1900
    long_audience = "audience-" + "x" * 400
    listed = OrgIssuer(
        issuer=long_issuer,
        jwks_url=long_url,
        audiences=["api", long_audience],
        enabled=True,
        version=1,
    )
    answer = OrgIssuersOutput(org="acme", issuers=[listed], takes_effect_within_s=30.0)
    sent = {"org": "acme", "issuer": long_issuer, "jwks_url": long_url}
    stored = _subject("org.issuers.set", sent, answer)
    assert stored["issuer"] == _cut(long_issuer)
    assert stored["jwks_url"] == _cut(long_url)
    assert stored["audiences"] == ["api", _cut(long_audience)]
    # Two issuers with one beginning read apart, and a delete's row names the set's issuer.
    deleted = OrgIssuersDeleteOutput(deleted=True, takes_effect_within_s=30.0)
    gone = _subject("org.issuers.delete", {"org": "acme", "issuer": long_issuer}, deleted)
    other = _subject("org.issuers.delete", {"org": "acme", "issuer": long_issuer + "b"}, deleted)
    assert gone["issuer"] == stored["issuer"] != other["issuer"]
    assert gone["issuer"]["text"] == other["issuer"]["text"]
    # A sign-in connection's issuer and client id, in a set's row and in a delete's.
    long_idp, long_client = "https://idp.acme.example/" + "t" * 900, "c" * 400
    made = _connections(_connection(issuer=long_idp, client_id=long_client))
    for row in (
        _subject("org.sso.set", {"org": "acme", "connection_id": CONNECTION}, made),
        _subject("org.sso.delete", _deleting(long_idp, long_client), None),
    ):
        assert (row["issuer"], row["client_id"]) == (_cut(long_idp), _cut(long_client))
    # A value within the bound is kept whole.
    assert audit.named(ISSUER) == ISSUER and audit.named(None) is None
    assert audit.named_url(JWKS) == JWKS and audit.named_url(None) is None


@pytest.mark.parametrize(
    ("url", "named"),
    [
        (
            f"https://reader:{SECRET}@keys.acme.example/jwks.json",
            "https://keys.acme.example/jwks.json",
        ),
        (
            f"https://keys.acme.example:8443/k.json?key={SECRET}",
            "https://keys.acme.example:8443/k.json",
        ),
        (f"https://keys.acme.example/jwks.json#{SECRET}", "https://keys.acme.example/jwks.json"),
        # Userinfo that reads as a host: the row names the host the keys are fetched from.
        (
            f"https://keys.acme.example.{'a' * 240}@other.example/k.json",
            "https://other.example/k.json",
        ),
    ],
)
def test_a_url_is_named_without_its_userinfo_query_and_fragment(url: str, named: str) -> None:
    assert audit.named_url(url) == {"text": named, **audit.digest(url)}


@pytest.mark.parametrize(
    "text", ["keys.acme.example/jwks.json", "https://", "https://[::1/k", ADDRESS]
)
def test_text_that_is_no_url_with_a_host_is_a_digest(text: str) -> None:
    assert audit.named_url(text) == audit.digest(text)


def test_org_domain_add_stores_nothing_and_writes_no_row() -> None:
    assert not OPERATIONS_BY_NAME["org.domain.add"].audit


def test_every_audited_org_and_person_op_records_an_outcome() -> None:
    audited = {
        op.name for op in ALL_OPERATIONS if op.audit and op.name.split(".")[0] in ("org", "person")
    }
    cases = [case.values for case in CASES if case.values[0] in audited]
    recorded = {name for name, *_ in cases}
    # An op of the groups is in one of the two: a case here, or the list above.
    assert not recorded & NO_OUTCOME
    assert audited == recorded | NO_OUTCOME
    for name in sorted(NO_OUTCOME):
        assert OUTCOME.isdisjoint(OPERATIONS_BY_NAME[name].output_model.model_fields), name
    for name, sent, answer, _stored in cases:
        assert OUTCOME & _subject(name, sent, answer).keys(), name

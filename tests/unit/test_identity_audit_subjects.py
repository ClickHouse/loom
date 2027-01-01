"""What the audit rows of the org's identity ops, of its default retention and of a live
source's removal record: the configuration the call changed, in clear; the call's outcome;
never a secret; an alias's person and address only as keyed hashes; a name the call sent
that matched nothing stored as null, with no hash and no length. `loom.audit_log` outlives
an erasure. A `namespace.register` row records whether the call wrote anything and whether
it created the namespace."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from server.identity.api.models import NamespaceRegisterInput, NamespaceRegisterOutput
from server.identity.api.models_aliases import (
    AliasAddOutput,
    AliasRemoveInput,
    AliasRemoveOutput,
    PersonAlias,
)
from server.identity.api.models_org_admins import OrgAdminChangeOutput
from server.identity.api.models_org_domains import OrgDomainRemoveOutput, OrgDomainVerifyOutput
from server.identity.api.models_org_identity import (
    OrgIdentitySourceOutput,
    OrgSetIdentitySourceInput,
    SourceName,
)
from server.identity.api.models_org_issuers import (
    OrgIssuer,
    OrgIssuersDeleteOutput,
    OrgIssuersOutput,
    OrgIssuersSetInput,
)
from server.identity.api.models_org_owner import OrgOwnerSet
from server.identity.api.models_org_retention import OrgRetentionOutput
from server.identity.api.models_org_scim import (
    OrgScimIssueOutput,
    OrgScimRevokeInput,
    OrgScimRevokeOutput,
)
from server.identity.api.models_org_sso import (
    OrgSsoConnection,
    OrgSsoDeleteInput,
    OrgSsoDeleteOutput,
    OrgSsoSetInput,
    OrgSsoSetOutput,
)
from server.identity.api.models_person import PersonRemoveOutput
from server.identity.app import attribution_settings, namespace, org_sso, person_aliases
from server.knowledge.app.attribution_optout import Planned
from server.live.api.models_sources import LiveSourceRemoveOutput
from server.observability import audit
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ISSUER = "https://tokens.acme.example/users"
JWKS = f"{ISSUER}/.well-known/jwks.json"
IDP = "https://idp.acme.example"
CLIENT = "loom-acme"
CONNECTION = "0b0e5d0e-58a5-4bb3-9a55-0d5b1c5f6f10"
TOKEN_ID = "ab" * 32
SECRET = "s3cret-value-never-audited"
PERSON = "robin.person"
# An email of PERSON's account, which a removal may name them by.
PERSON_EMAIL = "robin@acme.example"
ADDRESS = "robin@other.example"
VERIFIED_AT = "2030-01-02T03:04:05+00:00"
# An account's subject: a principal, which a row names in clear as it names its actor.
ACCOUNT = "sam"
# Text a delete's caller typed where the name of something stored goes: a pasted token.
TYPED = f"pasted-{SECRET}"
# A SCIM token's secret body, which reads as a token id.
TOKEN_BODY = "5ec0" * 16

# What a row says of the call's outcome: one of these keys.
OUTCOME = {"changed", "created", "deleted", "removed", "revoked"}

# The audited ops of the `org` and `person` groups whose row records no outcome: their
# answer holds no field named in `OUTCOME`. An op leaves the list when its row records one.
NO_OUTCOME = {
    # The three `org.*_ontology` rows say whether the call stored anything as `written`,
    # beside the term before and after it or an apply's counts.
    "org.apply_ontology",
    "org.create",
    "org.delete",
    # Its `verified_at` tells no first claim from a repeat: the router moves the time on each.
    "org.domain.verify",
    "org.register_ontology",
    "org.scim.issue",
    "org.set_embedding_endpoint",
    "org.set_inherited_ontology",
    "org.set_model_calls",
    "org.set_public_grants",
    "org.update",
    # Its answer counts what each step ended, all zero on a repeat: no field says it changed.
    "person.remove",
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
    subject = audit.op_subject(op, asked, body)
    stored: dict[str, Any] = json.loads(json.dumps(subject, sort_keys=True))
    return stored


def _cut(text: str) -> dict[str, Any]:
    """What a row holds of text it does not keep as given: the text cut to the bound, and
    its digest."""
    kept = text if len(text) <= audit.NAMED_CHARS else text[: audit.NAMED_CHARS - 1] + "…"
    return {"text": kept, **audit.digest(text)}


def _removing(person: str, address: str) -> AliasRemoveInput:
    """A removal's input as its handler leaves it once the store removed the alias of
    `PERSON`, whom the call named as `person`."""
    asked = AliasRemoveInput(org="acme", person=person, address=address)
    asked._holder = PERSON
    return asked


def _deleting(issuer: str, client_id: str, typed: str = CONNECTION) -> OrgSsoDeleteInput:
    """A delete's input as its handler leaves it once the store removed the connection,
    whose id the call `typed`."""
    asked = OrgSsoDeleteInput(org="acme", connection_id=typed)
    asked._removed = (CONNECTION, issuer, client_id)
    return asked


def _deleting_none(typed: str) -> OrgSsoDeleteInput:
    """A delete's input as its handler leaves it when the id the call `typed` named no
    connection."""
    asked = OrgSsoDeleteInput(org="acme", connection_id=typed)
    asked._removed = None
    return asked


def _revoking(token_id: str, held: bool) -> OrgScimRevokeInput:
    """A revoke's input as its handler leaves it: whether the org holds a token under the
    id the call named, live or revoked."""
    asked = OrgScimRevokeInput(org="acme", token_id=token_id)
    asked._held = held
    return asked


def _issuer(**stored: Any) -> OrgIssuer:
    """The org's issuer as a row of it reads: a create's, with `stored` over it."""
    fields = {"issuer": ISSUER, "jwks_url": JWKS, "audiences": ["api", "loom"], "enabled": True}
    return OrgIssuer(**fields | {"version": 1} | stored)


def _setting(sent: dict[str, Any], **written: Any) -> OrgIssuersSetInput:
    """A set's input as its handler leaves it once its statement wrote the issuer."""
    asked = OrgIssuersSetInput(**{"org": "acme", "issuer": ISSUER} | sent)
    asked._written = _issuer(**written)
    return asked


def _issuers(*listed: OrgIssuer) -> OrgIssuersOutput:
    """The org's issuers as a set answers them: another one, then those `listed`."""
    other = _issuer(issuer=f"{ISSUER}/staff", jwks_url=f"{JWKS}?staff", version=7)
    return OrgIssuersOutput(org="acme", issuers=[other, *listed], takes_effect_within_s=30.0)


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


def _connecting(sent: dict[str, Any], **written: Any) -> OrgSsoSetInput:
    """A set's input as its handler leaves it once its statement wrote the connection."""
    asked = OrgSsoSetInput(**{"org": "acme"} | sent)
    asked._written = _connection(**written)
    return asked


def _connections(*listed: OrgSsoConnection) -> OrgSsoSetOutput:
    """The org's connections as a set answers them: those `listed`."""
    return OrgSsoSetOutput(
        org="acme",
        connections=list(listed),
        takes_effect_within_s=30.0,
        connection_id=CONNECTION,
    )


def _alias(changed: bool) -> AliasAddOutput:
    alias = PersonAlias(alias_id="al-1", address=ADDRESS, state="pending", origin="admin")
    return AliasAddOutput(person=PERSON, alias=alias, changed=changed)


def _removal(**answered: Any) -> LiveSourceRemoveOutput:
    return LiveSourceRemoveOutput(name="events", summary="said", **answered)


def _org_admin(is_org_admin: bool, changed: bool) -> OrgAdminChangeOutput:
    return OrgAdminChangeOutput(
        org="acme", subject=ACCOUNT, is_org_admin=is_org_admin, changed=changed
    )


def _retention(changed: bool) -> OrgRetentionOutput:
    return OrgRetentionOutput(org="acme", retention_days=30, updated_by="lee", changed=changed)


DIRECTORY = SourceName("team", "directory")
OLD_DIRECTORY = SourceName("hr", "people")
_DESIGNATE = {"namespace": "team", "name": "directory"}


def _designating(
    sent: dict[str, Any], designated: SourceName | None, *ended: SourceName, changed: bool
) -> OrgSetIdentitySourceInput:
    """A designation or a clear as its handler left it: what it designated and ended, and
    whether it changed the designation."""
    asked = OrgSetIdentitySourceInput(org="acme", **sent)
    asked._written = designated, ended, changed
    return asked


def _designation(namespace: str | None = None, name: str | None = None) -> OrgIdentitySourceOutput:
    return OrgIdentitySourceOutput(org="acme", namespace=namespace, name=name)


def _designation_row(
    clear: bool, designated: SourceName | None, *ended: SourceName, changed: bool
) -> dict[str, Any]:
    return {
        "org": "acme",
        "clear": clear,
        "designated": None if designated is None else designated._asdict(),
        "ended": [source._asdict() for source in ended],
        "changed": changed,
    }


_ISSUER_ROW = {"org": "acme", "issuer": ISSUER, "jwks_url": JWKS, "audiences": ["api", "loom"]}
# The row of a set that created the issuer.
_CREATED_ROW = _ISSUER_ROW | {"enabled": True, "version": 1, "created": True}
_PERSON_ROW = {"org": "acme", "person": {"hmac": person_aliases.person_hmac("acme", PERSON)}}
_PERSON_ROW["address"] = {"hmac": person_aliases.address_hmac("acme", ADDRESS)}
_SOURCE = {"org": "acme", "namespace": "team", "name": "events"}
# What a removal answers, and its row records: of a source it removed, and of a name no
# source holds with no card left under it.
_REMOVED = {"removed": True, "dry_run": False, "operations": 2, "cards_retired": 3, "cards_kept": 1}
_NOTHING = _REMOVED | {"removed": False, "operations": 0, "cards_retired": 0, "cards_kept": 0}
_ALIAS = {"org": "acme", "person": PERSON, "address": ADDRESS}
_ORG_ADMIN = {"org": "acme", "subject": ACCOUNT}
_DAYS = {"org": "acme", "retention_days": 30}
_OWNER = {"org": "acme", "owner_email": ADDRESS}
# A key URL with a credential in its userinfo and in its query, and what the row names of it.
KEYED_JWKS = f"https://reader:{SECRET}@keys.acme.example/jwks.json?subscription-key={SECRET}"
_KEYED_ROW = {"jwks_url": _cut("https://keys.acme.example/jwks.json")}
# Entries of a connection's email domains as the handler stores them: three domains, one
# with a trailing dot and one not in its ASCII form, which the row keeps as stored, an
# address and text that is no domain.
LISTED = ["acme.example", "acme.example.", "bücher.example", ADDRESS, "d" * 300]
_LISTED_ROW: list[Any] = ["acme.example", "acme.example.", "bücher.example"]
_LISTED_ROW += [{"hmac": org_sso.entry_hmac("acme", text)} for text in (ADDRESS, "d" * 300)]
# What a call that creates a connection sends, and the row of a set that created it.
_CONNECT = {"issuer": IDP, "client_id": CLIENT, "client_secret": SECRET}
_CONNECT |= {"admin_group": "loom-admins"}
_CONNECTED_ROW = _connection().model_dump(mode="json") | {"secret_changed": True, "created": True}
# A connection as a set that switched it off wrote it.
_OFF = {"enabled": False, "serving": False, "version": 2}

# One row per call: the op, what was sent, the answer and the subject its row stores.
CASES = [
    pytest.param(
        "org.issuers.set",
        _setting(
            {"jwks_url": JWKS, "audiences": ["loom", "api"], "required_claims": {"azp": SECRET}},
            required_claims={"azp": SECRET},
        ),
        _issuers(_issuer(required_claims={"azp": SECRET})),
        _CREATED_ROW | {"required_claims": ["azp"]},
        id="an issuer created",
    ),
    pytest.param(
        "org.issuers.set",
        _setting({"enabled": False}, version=4, enabled=False),
        _issuers(_issuer(version=4, enabled=False)),
        _ISSUER_ROW | {"enabled": False, "version": 4, "created": False, "required_claims": None},
        id="an issuer changed, naming what it kept",
    ),
    pytest.param(
        "org.issuers.set",
        _setting({"jwks_url": KEYED_JWKS}, version=2, jwks_url=KEYED_JWKS),
        _issuers(_issuer(version=2, jwks_url=KEYED_JWKS)),
        _ISSUER_ROW
        | _KEYED_ROW
        | {"enabled": True, "version": 2, "created": False, "required_claims": None},
        id="a key URL that holds a credential",
    ),
    pytest.param(
        "org.issuers.set",
        _setting({"jwks_url": JWKS}),
        _issuers(_issuer(version=2, enabled=False)),
        _CREATED_ROW | {"required_claims": None},
        id="an issuer created, which the answer lists as a later set left it",
    ),
    pytest.param(
        "org.issuers.set",
        _setting({"jwks_url": JWKS}),
        _issuers(),
        _CREATED_ROW | {"required_claims": None},
        id="an issuer created, and deleted before the answer was read",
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
        {"org": "acme", "issuer": TYPED},
        OrgIssuersDeleteOutput(deleted=False, takes_effect_within_s=30.0),
        {"org": "acme", "issuer": None, "deleted": False},
        id="no issuer to delete, under the text the call typed",
    ),
    pytest.param(
        "org.sso.set",
        _connecting(_CONNECT),
        _connections(_connection()),
        _CONNECTED_ROW,
        id="a connection created",
    ),
    pytest.param(
        "org.sso.set",
        _connecting({"connection_id": CONNECTION, "enabled": False}, **_OFF),
        _connections(_connection(**_OFF)),
        _connection(**_OFF).model_dump(mode="json") | {"secret_changed": False, "created": False},
        id="a connection changed",
    ),
    pytest.param(
        "org.sso.set",
        _connecting(
            {"connection_id": CONNECTION, "email_domains": LISTED}, email_domains=LISTED, version=3
        ),
        _connections(_connection(email_domains=LISTED, version=3)),
        _connection(version=3).model_dump(mode="json")
        | {"email_domains": _LISTED_ROW, "secret_changed": False, "created": False},
        id="email domains, and entries that are none",
    ),
    pytest.param(
        "org.sso.set",
        _connecting(_CONNECT),
        _connections(_connection(**_OFF)),
        _CONNECTED_ROW,
        id="a connection created, which the answer lists as a later set left it",
    ),
    pytest.param(
        "org.sso.set",
        _connecting(_CONNECT),
        _connections(),
        _CONNECTED_ROW,
        id="a connection created, and deleted before the answer was read",
    ),
    pytest.param(
        "org.sso.delete",
        _deleting(f"https://reader:{SECRET}@idp.acme.example", CLIENT),
        OrgSsoDeleteOutput(deleted=True, takes_effect_within_s=30.0),
        {"org": "acme", "connection_id": CONNECTION, "deleted": True, "client_id": CLIENT}
        | {"issuer": _cut(IDP)},
        id="a connection deleted",
    ),
    pytest.param(
        "org.sso.delete",
        _deleting(IDP, CLIENT, typed=CONNECTION.replace("-", "").upper()),
        OrgSsoDeleteOutput(deleted=True, takes_effect_within_s=30.0),
        {"org": "acme", "connection_id": CONNECTION, "deleted": True, "client_id": CLIENT}
        | {"issuer": IDP},
        id="a connection deleted under another spelling of its id",
    ),
    pytest.param(
        "org.sso.delete",
        _deleting_none(TYPED),
        OrgSsoDeleteOutput(deleted=False, takes_effect_within_s=30.0),
        {"org": "acme", "connection_id": None, "deleted": False},
        id="no connection to delete, under the text the call typed",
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
        {"org": "acme", "domain": None, "removed": False},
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
        _removing(PERSON_EMAIL, ADDRESS.title()),
        AliasRemoveOutput(removed=True),
        _PERSON_ROW | {"removed": True},
        id="an alias removed under other spellings of its person and its address",
    ),
    pytest.param(
        "person.alias_remove",
        _ALIAS,
        AliasRemoveOutput(removed=False),
        {"org": "acme", "person": None, "address": None, "removed": False},
        id="no alias to remove",
    ),
    pytest.param(
        "person.remove",
        {"org": "acme", "subject": "Sam@Acme.example", "erase_rows": True},
        PersonRemoveOutput(
            org="acme",
            subject=ACCOUNT,
            org_admin_revoked=True,
            subjects=[ACCOUNT, "sam@acme.example"],
            sessions=2,
            tokens=1,
            grants_revoked=3,
            released=[ACCOUNT],
            erased_namespaces=[ACCOUNT],
            shared_owned=["team-docs"],
            erasure_ids=["e-own", "e-rows"],
        ),
        {"org": "acme", "subject": ACCOUNT, "erase_rows": True, "dry_run": False}
        | {"org_admin_revoked": True, "sessions": 2, "tokens": 1, "grants_revoked": 3}
        | {"released": [ACCOUNT]}
        | {"erasure_ids": ["e-own", "e-rows"]},
        id="a person removed, named as the org stores them",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE | {"apply": True},
        _removal(**_REMOVED),
        _SOURCE | _REMOVED,
        id="a source removed",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE | {"apply": True},
        _removal(**_NOTHING),
        _SOURCE | _NOTHING,
        id="no source to remove",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE | {"apply": True},
        _removal(**_NOTHING | {"cards_retired": 2}),
        _SOURCE | _NOTHING | {"cards_retired": 2},
        id="the cards left under a name no source holds, retired",
    ),
    pytest.param(
        "live.source.remove",
        _SOURCE,
        _removal(**_REMOVED | {"dry_run": True}),
        _SOURCE | _REMOVED | {"dry_run": True},
        id="a removal's dry run",
    ),
    pytest.param(
        "org.scim.revoke",
        _revoking(TOKEN_ID, held=True),
        OrgScimRevokeOutput(revoked=1),
        {"org": "acme", "token_id": TOKEN_ID, "revoked": 1},
        id="a token revoked",
    ),
    pytest.param(
        "org.scim.revoke",
        _revoking(TOKEN_ID, held=True),
        OrgScimRevokeOutput(revoked=0),
        {"org": "acme", "token_id": TOKEN_ID, "revoked": 0},
        id="a token the org holds as revoked, named by a revoke sent again",
    ),
    pytest.param(
        "org.scim.revoke",
        _revoking(TOKEN_BODY, held=False),
        OrgScimRevokeOutput(revoked=0),
        {"org": "acme", "token_id": None, "revoked": 0},
        id="no token to revoke, under a token's body pasted as its id",
    ),
    pytest.param(
        "org.scim.revoke",
        _revoking("", held=False),
        OrgScimRevokeOutput(revoked=2),
        {"org": "acme", "token_id": "", "revoked": 2},
        id="every token of the org revoked",
    ),
    pytest.param(
        "org.scim.revoke",
        _revoking("", held=False),
        OrgScimRevokeOutput(revoked=0),
        {"org": "acme", "token_id": "", "revoked": 0},
        id="every token of an org that holds none",
    ),
    pytest.param(
        "org.admin.add",
        _ORG_ADMIN,
        _org_admin(True, changed=True),
        _ORG_ADMIN | {"changed": True},
        id="an org admin made",
    ),
    pytest.param(
        "org.admin.add",
        _ORG_ADMIN,
        _org_admin(True, changed=False),
        _ORG_ADMIN | {"changed": False},
        id="an account that already was an org admin",
    ),
    pytest.param(
        "org.admin.remove",
        _ORG_ADMIN,
        _org_admin(False, changed=True),
        _ORG_ADMIN | {"changed": True},
        id="an org admin removed",
    ),
    pytest.param(
        "org.admin.remove",
        _ORG_ADMIN,
        _org_admin(False, changed=False),
        _ORG_ADMIN | {"changed": False},
        id="an org admin an earlier call removed",
    ),
    pytest.param(
        "org.set_retention",
        _DAYS,
        _retention(changed=True),
        _DAYS | {"changed": True},
        id="an org's default retention changed",
    ),
    pytest.param(
        "org.set_retention",
        _DAYS,
        _retention(changed=False),
        _DAYS | {"changed": False},
        id="an org's default retention set to the days it stored",
    ),
    pytest.param(
        "org.set_identity_source",
        _designating(_DESIGNATE, DIRECTORY, changed=True),
        _designation(*DIRECTORY),
        _designation_row(False, DIRECTORY, changed=True),
        id="an identity source designated where none was",
    ),
    pytest.param(
        "org.set_identity_source",
        _designating(_DESIGNATE, DIRECTORY, changed=False),
        _designation(*DIRECTORY),
        _designation_row(False, DIRECTORY, changed=False),
        id="the identity source the org already had designated again",
    ),
    pytest.param(
        "org.set_identity_source",
        _designating(_DESIGNATE, DIRECTORY, OLD_DIRECTORY, changed=True),
        _designation(*DIRECTORY),
        _designation_row(False, DIRECTORY, OLD_DIRECTORY, changed=True),
        id="an identity source designated in another's place",
    ),
    pytest.param(
        "org.set_identity_source",
        _designating({"clear": True}, None, DIRECTORY, changed=True),
        _designation(),
        _designation_row(True, None, DIRECTORY, changed=True),
        id="the org's identity source cleared",
    ),
    pytest.param(
        "org.set_identity_source",
        _designating({"clear": True}, None, changed=False),
        _designation(),
        _designation_row(True, None, changed=False),
        id="a clear where no source was designated",
    ),
    pytest.param(
        "org.owner.set",
        _OWNER,
        OrgOwnerSet(org="acme", owner_email=ADDRESS, changed=True),
        {"org": "acme", "changed": True},
        id="an org's owner address changed",
    ),
    pytest.param(
        "org.owner.set",
        _OWNER,
        OrgOwnerSet(org="acme", owner_email=ADDRESS, changed=False),
        {"org": "acme", "changed": False},
        id="an org's owner address set to the one it held",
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
    assert not [
        held for held in (SECRET, PERSON, PERSON_EMAIL, ADDRESS, TOKEN_BODY) if held.lower() in text
    ]


def test_a_call_no_handler_ran_on_gives_its_row_no_subject() -> None:
    # Nothing says what the call wrote or whether the org holds what it named: the subject
    # cannot be built, and the row holds nothing the call sent and nothing the answer lists.
    sent = {"org": "acme", "issuer": ISSUER, "jwks_url": KEYED_JWKS, "audiences": ["loom"]}
    sent |= {"required_claims": {"azp": SECRET}}
    assert _subject("org.issuers.set", sent, _issuers(_issuer(jwks_url=KEYED_JWKS))) == {}
    assert _subject("org.sso.set", {"org": "acme"} | _CONNECT, _connections(_connection())) == {}
    revoked = OrgScimRevokeOutput(revoked=0)
    assert _subject("org.scim.revoke", {"org": "acme", "token_id": TOKEN_BODY}, revoked) == {}
    deleted = OrgSsoDeleteOutput(deleted=True, takes_effect_within_s=30.0)
    assert _subject("org.sso.delete", {"org": "acme", "connection_id": CONNECTION}, deleted) == {}
    designation = {"org": "acme"} | _DESIGNATE
    assert _subject("org.set_identity_source", designation, _designation(*DIRECTORY)) == {}


# (clear, whether the call ended a designation, changed): a first designation, a repeat, a
# replacement, a clear that ended one and a clear that ended none.
_CHANGES = [
    (False, False, True),
    (False, False, False),
    (False, True, True),
    (True, True, True),
    (True, False, False),
]


@pytest.mark.parametrize(("clear", "ends", "changed"), _CHANGES)
async def test_a_designations_row_names_what_its_handler_wrote_not_what_the_answer_reads(
    monkeypatch: pytest.MonkeyPatch, clear: bool, ends: bool, changed: bool
) -> None:
    """Fails when the handler keeps nothing of what the call designated and ended, or of
    whether it changed the designation, for its row, or when the row names the designation
    its answer read after the call, which a later call can have changed."""
    from server.identity.app import org_identity as handlers
    from server.knowledge.app import org_identity
    from tests.unit.test_org_identity_turn import SRC

    designated = dataclasses.replace(SRC, namespace="team", name="directory")
    replaced = dataclasses.replace(SRC, namespace="hr", name="people", source_id="s0")
    ended = (replaced,) if ends else ()
    change = org_identity.Change(None if clear else designated, ended, changed=changed)
    monkeypatch.setattr(handlers, "current_auth", lambda: None)
    monkeypatch.setattr(handlers, "is_primary_session", lambda _auth: True)
    monkeypatch.setattr(
        org_identity, "clear" if clear else "designate", AsyncMock(return_value=change)
    )
    # Another call designated a source between this call's write and its answer's read.
    later = _designation("ops", "accounts")
    monkeypatch.setattr(handlers, "_answer", AsyncMock(return_value=later))
    sent = {"clear": True} if clear else _DESIGNATE
    asked = OrgSetIdentitySourceInput(org="acme", **sent)
    answer = await handlers.handle_set_identity_source(asked)
    old = (OLD_DIRECTORY,) if ends else ()
    assert _subject("org.set_identity_source", asked, answer) == _designation_row(
        clear, None if clear else DIRECTORY, *old, changed=changed
    )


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


def test_a_value_past_the_bound_is_its_beginning_and_the_digest_of_the_whole() -> None:
    long_issuer = "https://tokens.acme.example/" + "a" * 900
    long_url = "https://tokens.acme.example/" + "k" * 1900
    long_audience = "audience-" + "x" * 400
    written = {"issuer": long_issuer, "jwks_url": long_url, "audiences": ["api", long_audience]}
    asked = _setting({"issuer": long_issuer, "jwks_url": long_url}, **written)
    stored = _subject("org.issuers.set", asked, _issuers(_issuer(**written)))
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
    held = {"issuer": long_idp, "client_id": long_client}
    made = _connections(_connection(**held))
    removed = OrgSsoDeleteOutput(deleted=True, takes_effect_within_s=30.0)
    for row in (
        _subject("org.sso.set", _connecting({"connection_id": CONNECTION}, **held), made),
        _subject("org.sso.delete", _deleting(long_idp, long_client), removed),
    ):
        assert (row["issuer"], row["client_id"]) == (_cut(long_idp), _cut(long_client))
    # A value within the bound is kept whole, and one past it is cut to the bound.
    assert audit.named(ISSUER) == ISSUER and audit.named(None) is None
    assert audit.named("a" * 256) == "a" * 256
    assert audit.named("a" * 257)["text"] == "a" * 255 + "…"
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
        # The scheme and the host as stored, as a URL with nothing left out keeps them.
        (
            f"HTTPS://reader:{SECRET}@Keys.Acme.example/jwks.json",
            "HTTPS://Keys.Acme.example/jwks.json",
        ),
    ],
)
def test_a_url_is_named_without_its_userinfo_query_and_fragment(url: str, named: str) -> None:
    assert audit.named_url(url) == {"text": named, **audit.digest(named)}


def test_urls_that_differ_only_in_the_parts_left_out_have_one_row() -> None:
    # A digest or a length of the whole URL would confirm a guess of the credential.
    kept = "https://keys.acme.example/jwks.json"
    for url in (
        f"https://reader:{SECRET}@keys.acme.example/jwks.json",
        "https://reader:another-password@keys.acme.example/jwks.json",
        f"{kept}?subscription-key={SECRET}",
        f"{kept}#{SECRET}",
    ):
        assert audit.named_url(url) == _cut(kept), url
    # In a row: two key URLs with different passwords.
    rows = [
        _subject(
            "org.issuers.set",
            _setting({"jwks_url": url}, version=2, jwks_url=url),
            _issuers(_issuer(version=2, jwks_url=url)),
        )
        for url in (KEYED_JWKS, KEYED_JWKS.replace(SECRET, "another-password"))
    ]
    assert rows[0] == rows[1] and rows[0]["jwks_url"] == _cut(kept)


@pytest.mark.parametrize(
    "text",
    [
        "keys.acme.example/jwks.json",
        "https://",
        "https://[::1/k",
        ADDRESS,
        # A credential where a URL's userinfo goes, in text with no host, no scheme, and a
        # host that cannot be read.
        f"https://reader:{SECRET}@/jwks.json",
        f"//reader:{SECRET}@keys.example/jwks.json",
        f"https://reader:{SECRET}@[::1/jwks.json",
    ],
)
def test_text_that_is_no_url_with_a_scheme_and_a_host_leaves_no_text_hash_or_length(
    text: str,
) -> None:
    # A hash or a length of the whole text would confirm a guess of a credential in it.
    assert audit.named_url(text) is None
    # In a row: a removed connection whose stored issuer is such text.
    removed = OrgSsoDeleteOutput(deleted=True, takes_effect_within_s=30.0)
    stored = _subject("org.sso.delete", _deleting(text, CLIENT), removed)
    assert stored == {
        "org": "acme",
        "connection_id": CONNECTION,
        "deleted": True,
        "issuer": None,
        "client_id": CLIENT,
    }


def test_org_domain_add_is_not_an_audited_op() -> None:
    assert not OPERATIONS_BY_NAME["org.domain.add"].audit


def test_every_audited_org_and_person_op_records_an_outcome() -> None:
    audited = {
        op.name for op in ALL_OPERATIONS if op.audit and op.name.split(".")[0] in ("org", "person")
    }
    cases = [case.values for case in CASES if case.values[0] in audited]
    # An op of the groups has a case here whose row records an outcome, or is in the list
    # above, where a case's row records none.
    assert audited == {name for name, *_ in cases} | NO_OUTCOME
    for name in sorted(NO_OUTCOME):
        assert OUTCOME.isdisjoint(OPERATIONS_BY_NAME[name].output_model.model_fields), name
    for name, sent, answer, _stored in cases:
        recorded = OUTCOME & _subject(name, sent, answer).keys()
        assert bool(recorded) == (name not in NO_OUTCOME), name


# A root secret, and the keyed hashes in the org `acme` under it that an alias's rows
# store of `ADDRESS` and of `PERSON` and an org.sso.set row of `ADDRESS`: the rows already
# stored hold these values.
_PINNED_SECRET = "pinned-root-secret-for-the-identity-audit-hashes"
_PINNED_ALIAS = "8d022d741d5b3e3ad5142c47e29d0a677ea57a97a90471afa912d7caa7533863"
_PINNED_PERSON = "367dfc9d197d0f5f488e8bfb0f3b4b29c31fae5d1e43fe7ed1cc5606d2a4987e"
_PINNED_SSO_ENTRY = "a4984dccd298b97b8fc68aaf0119cef15470947627a04590197987d954102ca4"


def _address_rows() -> list[dict[str, Any]]:
    """The rows that hold `ADDRESS`: an alias's add, its removal under other spellings of
    the address and the person, and a set that typed it into a connection's email
    domains."""
    listed = {"connection_id": CONNECTION, "email_domains": [ADDRESS]}
    connected = _connecting(listed, email_domains=[ADDRESS], version=3)
    answer = _connections(_connection(email_domains=[ADDRESS], version=3))
    return [
        _subject("person.alias_add", _ALIAS, _alias(True)),
        _subject(
            "person.alias_remove",
            _removing(PERSON_EMAIL, ADDRESS.title()),
            AliasRemoveOutput(removed=True),
        ),
        _subject("org.sso.set", connected, answer),
    ]


def test_an_address_or_a_person_is_held_as_a_hash_keyed_by_the_root_secret_and_bound_to_the_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row holds a hash of an address or a person a reader computes without
    the root secret, when a value hashed in one org or under one label gives the value of
    another, or when the label, the hashed value or the secret's use changes: the rows
    already stored hold the pinned values, so a change would part them from every new
    row, and an add from its removal."""
    monkeypatch.setattr(settings, "jwt_secret", _PINNED_SECRET)
    added, removed, connected = _address_rows()
    written = json.dumps([added, removed, connected])
    spelled = (ADDRESS, ADDRESS.lower(), PERSON, PERSON_EMAIL)
    unkeyed = [hashlib.sha256(a.encode()).hexdigest() for a in spelled]
    assert not [h for h in unkeyed if h in written]
    assert added["address"] == removed["address"] == {"hmac": _PINNED_ALIAS}
    assert added["person"] == removed["person"] == {"hmac": _PINNED_PERSON}
    assert connected["email_domains"] == [{"hmac": _PINNED_SSO_ENTRY}]
    assert person_aliases.address_hmac("other", ADDRESS) != _PINNED_ALIAS
    assert person_aliases.person_hmac("other", PERSON) != _PINNED_PERSON
    assert person_aliases.address_hmac("acme", PERSON) != _PINNED_PERSON
    assert org_sso.entry_hmac("other", ADDRESS) != _PINNED_SSO_ENTRY
    monkeypatch.setattr(settings, "jwt_secret", _PINNED_SECRET + "-rotated")
    assert person_aliases.address_hmac("acme", ADDRESS) != _PINNED_ALIAS
    assert person_aliases.person_hmac("acme", PERSON) != _PINNED_PERSON


# The org and the name the registration cases register: no other case's, since a
# registration leaves the name's settings in this process's caches.
REGISTRY_ORG, REGISTERED = "registry-acme", "launch"


def _written(registry: RecordingCH) -> list[dict[str, Any]]:
    return registry.inserted("loom.namespaces")


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """An org under ClickHouse alone where nobody registered `REGISTERED`, called by
    `ACCOUNT`, who administers the namespaces it registers. The registry row is read as
    last written: none until a call registers the name."""
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.namespaces", lambda *_: _written(ch)[-1:])

    async def is_admin(*_a: Any, **_k: Any) -> bool:
        return True

    ch.install(monkeypatch, "server.identity.app.namespace")
    monkeypatch.setattr(namespace, "resolve_subject", lambda *_a, **_k: ACCOUNT)
    monkeypatch.setattr(namespace, "_is_admin", is_admin)
    return ch


def _registering(**fields: Any) -> NamespaceRegisterInput:
    return NamespaceRegisterInput(
        org=REGISTRY_ORG, namespace=REGISTERED, owner_email=ACCOUNT, **fields
    )


async def _registration(**fields: Any) -> dict[str, Any]:
    """The subject of the row of a `namespace.register` call, built from the answer its
    handler gave."""
    sent = _registering(**fields)
    return _subject("namespace.register", sent, await namespace.handle_namespace_register(sent))


async def test_a_registration_row_says_whether_the_call_created_the_namespace(
    registry: RecordingCH,
) -> None:
    """Fails when the row of a first registration and the row of a change of a registered
    namespace's settings hold the same `created`, so a reader of the audit log cannot
    tell who created the namespace."""
    first = await _registration(visibility="public")
    assert (first["created"], first["namespace"]) == (True, REGISTERED)
    assert first["visibility"] == "public" and len(_written(registry)) == 1
    change = await _registration(description="the launch plans")
    assert (change["created"], change["namespace"]) == (False, REGISTERED)
    assert len(_written(registry)) == 2
    # Both calls wrote the row.
    assert (first["registered"], change["registered"]) == (True, True)


async def test_a_dry_run_of_a_new_name_records_no_creation(registry: RecordingCH) -> None:
    """A dry run writes nothing, so its row names no creation, and the call that then
    registers the name records it."""
    dry = await _registration(dry_run=True)
    assert (dry["registered"], dry["created"]) == (False, False) and _written(registry) == []
    assert (await _registration())["created"] is True


async def test_a_previewed_change_sent_without_its_value_records_that_it_wrote_nothing(
    registry: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row of a call that changes the opt-out list and sends no
    `preview_sha256` reads as a write: the call answers its preview and writes nothing,
    and its input holds `dry_run` false, so only `registered` says so."""

    async def one_person_joins(*_a: Any, **_k: Any) -> attribution_settings.Change:
        # The change as planned over a namespace with no meeting map.
        return attribution_settings.Change(
            Planned((), (), (), (), 0, False, "0" * 64, joining=1, leaving=0)
        )

    monkeypatch.setattr(attribution_settings, "plan", one_person_joins)
    row = await _registration(attribution_opt_out_add=[ADDRESS])
    assert (row["dry_run"], row["registered"], row["created"]) == (False, False, False)
    assert row["attribution_opt_out_add"] == 1 and _written(registry) == []


def test_a_registration_row_counts_the_opt_out_people_and_names_none() -> None:
    """The row keeps each opt-out list as how many people it names, beside the answer's
    two values."""
    listed = ["Ana Ruiz <ana@other.example>", ADDRESS]
    sent = _registering(attribution_opt_out_add=listed, dry_run=True)
    answer = NamespaceRegisterOutput(
        registered=False, namespace=REGISTERED, updated_at=datetime.fromisoformat(VERIFIED_AT)
    )
    row = _subject("namespace.register", sent, answer)
    assert (row["attribution_opt_out_add"], row["registered"], row["created"]) == (2, False, False)
    assert "other.example" not in json.dumps(row)

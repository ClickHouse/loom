"""The hash an audit row names a removed, excluded or retired document by
(`removal_audit.address_hmac`). `loom.audit_log` is not erased and an address can end in
an upstream title's words, so a row holds neither the address nor a hash a reader can
compute from a guessed address: only an HMAC of the address's sha256 under a key derived
from the root secret, bound to the org and the namespace the row is filed under."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.app import removal_audit
from server.observability import audit
from server.settings import settings

ORG, NS = "acme", "legal"
# An address whose last part is an upstream title's words.
ADDRESS = "https://tracker.example/issues/4471-ana-ruiz-leave-request"


def _expected(org: str, namespace: str, address: str) -> str:
    """The keyed hash as an operator who holds the root secret computes it offline, over
    the address's sha256 hex."""
    key = hmac.new(settings.jwt_secret.encode(), b"document-audit", hashlib.sha256).digest()
    sha256 = hashlib.sha256(address.encode()).hexdigest()
    value = json.dumps([org, namespace, sha256], separators=(",", ":"), ensure_ascii=False)
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str, dict[str, Any]]]:
    out: list[tuple[str, str, str, dict[str, Any]]] = []

    async def emit_many(
        event_type: str, *, org: str, namespace: str, subjects: list[dict[str, Any]], **_: Any
    ) -> None:
        out.extend((event_type, org, namespace, s) for s in subjects)

    monkeypatch.setattr(audit, "emit_many", emit_many)
    return out


@pytest.mark.parametrize(
    "event_type", [removal_audit.REMOVED, removal_audit.DEFERRED, removal_audit.PURGED]
)
async def test_a_removal_row_names_its_document_by_the_keyed_hash_alone(
    emitted: list[tuple[str, str, str, dict[str, Any]]], event_type: str
) -> None:
    """Fails when a removal's audit row holds the address, its unkeyed sha256 (which any
    reader of the log can compute from a guessed address), or a value other than the
    HMAC of `[org, namespace, sha256 of the address]` under the `document-audit` key."""
    row = removal_audit.RemovedRow(
        ORG, NS, ADDRESS, "tracker_issue", datetime(2026, 11, 4, 15), "erasure", "tracker"
    )
    await removal_audit.audit_removed([row], event_type=event_type, pass_id="p_1", actor="w")
    ((emitted_type, org, namespace, subject),) = emitted
    assert (emitted_type, org, namespace) == (event_type, ORG, NS)
    stored = json.dumps(subject)
    assert ADDRESS not in stored and "ana-ruiz" not in stored
    assert hashlib.sha256(ADDRESS.encode()).hexdigest() not in stored
    assert "address_sha256" not in subject
    assert subject["address_hmac"] == _expected(ORG, NS, ADDRESS)


def test_the_keyed_hash_binds_the_org_and_the_namespace() -> None:
    """Fails when a guess hashed in one namespace or org (a namespace admin's document
    check, an exclusion that changes nothing) matches a row of another."""
    here = removal_audit.address_hmac(ORG, NS, ADDRESS)
    assert here == _expected(ORG, NS, ADDRESS)
    assert here != removal_audit.address_hmac(ORG, "eng", ADDRESS)
    assert here != removal_audit.address_hmac("globex", NS, ADDRESS)
    assert here != removal_audit.address_sha256(ADDRESS)
    # The address as stored: another case is another address.
    assert here != removal_audit.address_hmac(ORG, NS, ADDRESS.upper())


def test_the_keyed_hash_of_a_sha256_is_that_of_its_address() -> None:
    """Fails when the keyed hash a day's check computes from the sha256 a row of an
    earlier build holds is not the one this build writes for the same address: the
    check would then read the transcript's later rows as another document's."""
    sha256 = removal_audit.address_sha256(ADDRESS)
    assert removal_audit.sha256_hmac(ORG, NS, sha256) == removal_audit.address_hmac(
        ORG, NS, ADDRESS
    )
    assert removal_audit.sha256_hmac(ORG, "eng", sha256) != removal_audit.address_hmac(
        ORG, NS, ADDRESS
    )


def test_a_rotated_root_secret_gives_every_address_another_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the keyed hash of an address stays the same after the root secret
    changes: the key is then not derived from the secret."""
    before = removal_audit.address_hmac(ORG, NS, ADDRESS)
    monkeypatch.setattr(settings, "jwt_secret", settings.jwt_secret + "-rotated")
    assert removal_audit.address_hmac(ORG, NS, ADDRESS) != before

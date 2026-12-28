"""Who asked for a removal for good, and why: the requester the server stores and the
audit log names, and the reasons every caller offers."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.errors import BadConfigError
from server.knowledge.app.removal_audit import audit_requester, requester_hmac
from server.knowledge.domain.removal_request import requester_of
from server.knowledge.domain.removals import PRIVACY_REMOVAL_MIGRATION, REASONS

_ROOT = Path(__file__).resolve().parents[2]


def test_requesters_are_stored_case_folded_and_named_as_the_audit_log_names_them() -> None:
    assert requester_of("", "Human:Ana@Example.com") == "human:ana@example.com"
    assert requester_of(" USER:U-1 ", "human:x") == "user:u-1"
    assert requester_of("ada@example.com", "") == "ada@example.com"
    for bad in ("ada", "ada@localhost", "a b@example.com", "team:ops", "x" * 300 + "@example.com"):
        with pytest.raises(BadConfigError) as refused:
            requester_of(bad, "human:x")
        assert refused.value.to_detail()["reason"] == "requester_invalid"
    assert audit_requester("acme", "team", " Process:Sync ") == {"requester": "process:sync"}
    # An address only as a hash keyed by the root secret and bound to the namespace.
    keyed = {"requester": {"hmac": requester_hmac("acme", "team", "ada@example.com")}}
    assert audit_requester("acme", "team", "Ada@Example.com") == keyed
    assert audit_requester("other", "team", "ada@example.com") != keyed
    assert audit_requester("acme", "other", "ada@example.com") != keyed
    # None sent: the caller asked, whom the row's actor names; a refused one wrote nothing.
    assert audit_requester("acme", "team", "") == {}
    assert audit_requester("acme", "team", "the legal team") == {}


def test_every_caller_offers_the_reasons_the_server_takes() -> None:
    from loom.cli_source_rules import REASONS as SDK_REASONS

    assert REASONS == SDK_REASONS


def test_the_fleet_gate_waits_for_the_migration_that_adds_the_requester() -> None:
    [path] = (_ROOT / "schemas" / "migrations").glob(f"{PRIVACY_REMOVAL_MIGRATION}_*.sql")
    sql = path.read_text()
    for table in ("knowledge_source_rules", "knowledge_source_changes"):
        assert f"loom.{table}" in sql
    assert sql.count("ADD COLUMN IF NOT EXISTS requester") == 2

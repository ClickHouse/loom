"""`audit.list`'s term filter: `term_kind`, and `term_name` with it, keep the rows of one
team vocabulary term's history, matched on the kind and name every audited ontology op
writes in its subject, dry runs left out. CH-free: the statements are recorded
(`tests/unit/ch_fake.py`)."""

from __future__ import annotations

from typing import Any

import pydantic
import pytest

from server.core.errors import ValidationError
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit as handler
from server.insights.store import audit as audit_store
from server.operations.registry import ALL_OPERATIONS
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "billing"


@pytest.fixture()
def admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller reads the namespace's audit."""
    import server.auth.authz as authz
    import server.identity.app.restricted_access as restricted

    async def in_scope(*_: Any, **__: Any) -> bool:
        return True

    async def noted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(authz, "row_in_scope", in_scope)
    monkeypatch.setattr(restricted, "note_restricted_access", noted)


@pytest.fixture()
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    fake = RecordingCH().on("FROM loom.audit_log", [])
    return fake.install(monkeypatch, "server.insights.app.audit")


def _sql(ch: RecordingCH) -> tuple[str, dict[str, Any]]:
    [page] = ch.statements("FROM loom.audit_log")
    return " ".join(page.sql.split()), page.params


async def test_a_term_read_is_the_terms_ontology_rows(admitted: None, ch: RecordingCH) -> None:
    """Fails when the read matches the name over every event (a memory key named
    `customer`), over another kind (a relation named `customer`), or reads a preview."""
    await handler.handle_audit_list(
        AuditListInput(org=ORG, namespace=NS, term_kind="entity_type", term_name="Sales/Order")
    )
    sql, params = _sql(ch)
    # the namespace's rows and the org layer's, which it inherits
    assert (
        "AND (namespace = {ns:String} OR (namespace = '-' AND event_type IN "
        "{org_ontology_events:Array(String)}))"
    ) in sql
    assert params["org_ontology_events"] == list(audit_store.ORG_ONTOLOGY_EVENTS)
    assert "AND event_type IN {term_events:Array(String)}" in sql
    assert "AND JSONExtractString(subject, 'kind') = {term_kind:String}" in sql
    assert "AND JSONExtractString(subject, 'name') = {term_name:String}" in sql
    assert "AND NOT JSONExtractBool(subject, 'dry_run')" in sql
    assert params["term_events"] == list(audit_store.ONTOLOGY_EVENTS)
    assert (params["term_kind"], params["term_name"]) == ("entity_type", "Sales/Order")
    # A term's history is a key range: no time bound unless the caller sends one.
    assert "since" not in params


async def test_the_orgs_own_rows_keep_the_term_beside_the_erasure_clause(
    admitted: None, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of the org's own rows (`namespace="-"`), which adds the
    erasures that span namespaces a hidden namespace leaves out, loses the term or sends
    the erasure clause as one."""
    import server.auth.context as context

    async def one_hidden(org: str) -> list[str]:
        return ["secret"]

    async def every_collection(org: str) -> None:
        return None

    monkeypatch.setattr(context, "org_wide_read_hidden", one_hidden)
    monkeypatch.setattr(context, "readable_collections", every_collection)
    await handler.handle_audit_list(
        AuditListInput(org=ORG, namespace="-", term_kind="relation_verb", term_name="fixes")
    )
    sql, params = _sql(ch)
    assert "AND NOT (namespace = '-' AND startsWith(event_type, 'erasure.')" in sql
    assert " ".join(audit_store._TERM_MATCH.split()) in sql
    assert (params["ns"], params["erasure_org"], params["erasure_hidden"]) == (
        "-",
        ORG,
        ["secret"],
    )
    assert (params["term_kind"], params["term_name"]) == ("relation_verb", "fixes")


async def test_an_org_wide_read_keeps_the_term_beside_the_scope_and_the_erasure_clause(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the org-wide read (`namespace` unset: `loom audit term --scope org`, the
    dashboard's org-admin read) loses the term, the caller's scope or the erasure clause
    that leaves out a hidden namespace's erasures."""
    import server.auth.context as context

    where = " AND namespace NOT IN {ns_hidden:Array(String)}"

    async def whole_org(org: str) -> context.OrgScopeFilter:
        return context.OrgScopeFilter(
            accessible=True, where=where, params={"ns_hidden": ["secret"]}, hidden=("secret",)
        )

    async def every_collection(org: str) -> None:
        return None

    monkeypatch.setattr(context, "resolve_org_scope", whole_org)
    monkeypatch.setattr(context, "readable_collections", every_collection)
    await handler.handle_audit_list(
        AuditListInput(org=ORG, namespace=None, term_kind="entity_type", term_name="customer")
    )
    sql, params = _sql(ch)
    assert where in sql and "AND namespace = {ns:String}" not in sql
    assert "AND NOT (namespace = '-' AND startsWith(event_type, 'erasure.')" in sql
    assert " ".join(audit_store._TERM_MATCH.split()) in sql
    assert "AND JSONExtractString(subject, 'name') = {term_name:String}" in sql
    assert (params["ns_hidden"], params["erasure_org"], list(params["erasure_hidden"])) == (
        ["secret"],
        ORG,
        ["secret"],
    )
    assert (params["term_kind"], params["term_name"]) == ("entity_type", "customer")


@pytest.mark.parametrize(
    "document",
    [{"document": "drive://doc-1"}, {"document_source": "zoom", "document_day": "2026-12-01"}],
)
async def test_a_term_beside_a_document_check_is_refused_before_any_read(
    ch: RecordingCH, document: dict[str, str]
) -> None:
    """Fails when the call answers an empty page, which no row can fill (a row is about a
    document or about a term) and which reads as a document with no deletion record."""
    with pytest.raises(ValidationError) as e:
        await handler.handle_audit_list(
            AuditListInput(org=ORG, namespace=NS, term_kind="entity_type", **document)
        )
    detail = e.value.to_detail()
    assert (detail["reason"], detail["field"]) == ("term_beside_document", "term_kind")
    assert detail["message"].startswith("audit.list: ")
    assert not ch.calls


async def test_a_kind_alone_reads_every_term_of_it(admitted: None, ch: RecordingCH) -> None:
    await handler.handle_audit_list(AuditListInput(org=ORG, namespace=NS, term_kind="attribute"))
    sql, params = _sql(ch)
    assert params["term_kind"] == "attribute"
    assert "term_name" not in params and "'name'" not in sql


async def test_a_read_without_a_term_has_no_term_clause(admitted: None, ch: RecordingCH) -> None:
    await handler.handle_audit_list(AuditListInput(org=ORG, namespace=NS))
    sql, params = _sql(ch)
    assert "term_events" not in params and "JSONExtract" not in sql


async def test_a_name_without_its_kind_is_refused_before_any_read(ch: RecordingCH) -> None:
    """Fails when `term_name` alone reads as no filter: the answer would be every row,
    taken as the term's history."""
    with pytest.raises(ValidationError) as e:
        await handler.handle_audit_list(AuditListInput(org=ORG, namespace=NS, term_name="customer"))
    detail = e.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    assert (detail["reason"], detail["field"]) == ("term_kind_missing", "term_name")
    assert detail["message"].startswith("audit.list: ")
    assert not ch.calls


@pytest.mark.parametrize(
    "fields", [{"term_kind": "column"}, {"term_kind": "entity_type", "term_name": ""}]
)
def test_an_unknown_kind_or_an_empty_name_is_refused_by_the_input(fields: dict[str, str]) -> None:
    with pytest.raises(pydantic.ValidationError):
        AuditListInput(org=ORG, namespace=NS, **fields)


def test_every_audited_ontology_op_is_a_term_event() -> None:
    """Fails when an audited op that changes one term is missing from ONTOLOGY_EVENTS: a
    term's history would leave its rows out. Every such op is named `*_ontology`, and
    writes the term's `kind` and `name` in its subject."""
    audited = {op.name for op in ALL_OPERATIONS if op.audit and op.name.endswith("_ontology")}
    assert set(audit_store.ONTOLOGY_EVENTS) == audited

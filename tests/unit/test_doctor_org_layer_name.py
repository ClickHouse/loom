"""The `org_layer_name` doctor line (`doctor._doctor_org_layer_name_check`): a namespace
named `_org`, the reserved namespace of the org layer, and the vocabulary rows a build
before the org layer stored under that name, which become org terms once the org
migration applies."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import doctor
from server.identity.domain.ontology_layers import ONTOLOGY_ORG_MIGRATION


def _answers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    named: list[dict[str, Any]],
    held: list[dict[str, Any]],
    applied: bool,
) -> list[str]:
    """The statements the line sends, as it sends them."""
    sent: list[str] = []

    def rows(_settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sent.append(sql)
        if "loom.namespaces" in sql:
            return named
        if "loom.namespace_ontology" in sql:
            return held
        assert params == {"n": f"{ONTOLOGY_ORG_MIGRATION}_"}
        return [{"filename": f"{ONTOLOGY_ORG_MIGRATION}_ontology_org_gate.sql"}] if applied else []

    monkeypatch.setattr(doctor, "_doctor_ch_query", rows)
    return sent


def test_rows_under_org_before_the_org_migration_are_named_with_their_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an upgrade would turn a namespace's rows into org terms unannounced."""
    _answers(monkeypatch, named=[], held=[{"org": "acme", "terms": 3}], applied=False)
    name, grade, detail = doctor._doctor_org_layer_name_check(SimpleNamespace())
    assert (name, grade) == ("org_layer_name", doctor.WARN)
    assert detail.startswith("vocabulary rows under _org in org acme (3 terms) become org terms")
    assert detail.endswith("move them to an ordinary namespace and retire them first")


def test_once_applied_the_rows_are_the_org_layer_and_only_a_directory_row_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _answers(monkeypatch, named=[], held=[{"org": "acme", "terms": 3}], applied=True)
    assert doctor._doctor_org_layer_name_check(SimpleNamespace())[1] == doctor.PASS
    # the rows under the name are not counted, a FINAL scan of every org's
    assert not [sql for sql in sent if "loom.namespace_ontology" in sql]
    _answers(monkeypatch, named=[{"org": "acme"}], held=[], applied=True)
    grade, detail = doctor._doctor_org_layer_name_check(SimpleNamespace())[1:]
    assert grade == doctor.WARN
    assert detail.startswith("a namespace named _org is registered in org acme")


def test_the_line_warns_on_an_unreadable_store_and_is_skipped_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: object) -> list[dict[str, Any]]:
        raise ConnectionError("down")

    monkeypatch.setattr(doctor, "_doctor_ch_query", boom)
    assert doctor._doctor_org_layer_name_check(SimpleNamespace())[1] == doctor.WARN
    assert "org_layer_name" in [n for n, _, _ in doctor._doctor_ch_read_checks(None)]


def test_under_postgres_the_directory_row_is_read_from_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the line reads the directory's column-store mirror under the Postgres
    authority, where the head holds it."""
    from server.core import pg, pg_registry

    _answers(monkeypatch, named=[], held=[], applied=True)
    asked: list[tuple[str, int]] = []

    async def orgs_holding(_conn: Any, namespace: str, *, limit: int) -> list[str]:
        asked.append((namespace, limit))
        return ["acme"]

    def head_read(read: Any) -> Any:
        import asyncio

        return asyncio.run(read(None))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_registry, "orgs_holding", orgs_holding)
    monkeypatch.setattr(doctor, "_doctor_pg_read", head_read)
    grade, detail = doctor._doctor_org_layer_name_check(SimpleNamespace())[1:]
    assert asked == [("_org", 20)]
    assert grade == doctor.WARN
    assert detail.startswith("a namespace named _org is registered in org acme")

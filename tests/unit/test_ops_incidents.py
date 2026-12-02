"""ops.incidents: the current incidents from readiness, provider health, worker streaks
and the org's request failures; an unread source is named in `degraded`, never a 500."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.core import readiness
from server.insights.api.models_ops import OpsIncidentsInput
from server.insights.app.incidents import handle_ops_incidents
from server.observability import degradations, provider_health
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, server_error


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(readiness, "_CHECKS", {})
    monkeypatch.setattr(readiness, "_draining", False)
    provider_health.reset()
    degradations.begin()
    yield
    provider_health.reset()


def _ch(monkeypatch: pytest.MonkeyPatch, *, workers=(), sli=()) -> RecordingCH:
    ch = RecordingCH().on("loom.worker_status", list(workers)).on("sli_minute", list(sli))
    return ch.install(monkeypatch)


@pytest.mark.asyncio
async def test_a_healthy_deployment_answers_ok_with_no_incident(monkeypatch) -> None:
    ch = _ch(monkeypatch, sli=[{"slo_class": "code", "requests": 500, "server_errors": 3}])

    out = await handle_ops_incidents(OpsIncidentsInput(org="acme"))

    assert (out.status, out.incidents) == ("ok", [])
    assert out.window_minutes == settings.ops_incidents_window_minutes
    assert degradations.current() == []
    (sli,) = ch.statements("sli_minute")
    assert sli.params["org"] == "acme"  # the caller's org only


@pytest.mark.asyncio
async def test_each_source_lists_its_incident_errors_first(monkeypatch) -> None:
    readiness.register("clickhouse", lambda: readiness.result(False, "no answer within 2 s"))
    readiness.register(
        "code_registry", lambda: readiness.result(False, "registry unread"), required=False
    )
    provider_health.record_failure("embedding:openai", "ReadTimeout")
    provider_health.record_failure("rerank", "input_order_kept")
    provider_health.record_success("rerank")  # recovered: not an incident
    finished = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=4)
    _ch(
        monkeypatch,
        workers=[
            {
                "worker": "embedding_worker",
                "consecutive_failures": 5,
                "error_class": "DatabaseError",
                "last_finished": finished,
            }
        ],
        sli=[
            {"slo_class": "code", "requests": 1618, "server_errors": 1618},
            {"slo_class": "read", "requests": 200, "server_errors": 2},  # under the share
            {"slo_class": "write", "requests": 5, "server_errors": 5},  # under the floor
        ],
    )

    out = await handle_ops_incidents(OpsIncidentsInput(org="acme"))

    assert out.status == "degraded"
    got = [(i.kind, i.subject, i.severity) for i in out.incidents]
    assert got == [
        ("readiness", "clickhouse", "error"),
        ("requests", "code", "error"),
        ("provider", "embedding:openai", "warn"),
        ("readiness", "code_registry", "warn"),
        ("worker", "embedding_worker", "warn"),
    ]
    by = {i.subject: i for i in out.incidents}
    assert by["clickhouse"].detail == "no answer within 2 s"
    assert (
        by["code"].detail == f"1618 of 1618 calls failed on the server in {out.window_minutes} min"
    )
    assert by["embedding:openai"].detail == "ReadTimeout"
    assert by["embedding_worker"].detail == "5 failed passes in a row (DatabaseError)"
    assert 230 <= (by["embedding_worker"].age_s or 0) <= 300


@pytest.mark.asyncio
async def test_a_provider_failure_older_than_the_window_is_not_current(monkeypatch) -> None:
    provider_health.record_failure("classify", "caller_type_kept")
    _ch(monkeypatch)
    window_s = settings.ops_incidents_window_minutes * 60
    monkeypatch.setattr(
        provider_health,
        "status",
        lambda: {
            "degraded": True,
            "providers": {"classify": {"failing": True, "last_error_age_s": window_s + 1}},
        },
    )

    out = await handle_ops_incidents(OpsIncidentsInput(org="acme"))

    assert out.incidents == []


@pytest.mark.asyncio
async def test_an_unread_source_is_named_in_degraded_and_the_others_answer(monkeypatch) -> None:
    def _down(sql, params):
        raise server_error("Connection refused", code=210)

    readiness.register("migrations", lambda: readiness.result(False, "pending: 200_x.sql"))
    RecordingCH().on("loom.worker_status", _down).on("sli_minute", _down).install(monkeypatch)

    out = await handle_ops_incidents(OpsIncidentsInput(org="acme"))

    assert [(i.kind, i.subject) for i in out.incidents] == [("readiness", "migrations")]
    notes = degradations.current()
    assert [n.split(" (")[0] for n in notes] == [
        "ops.incidents: workers_unread",
        "ops.incidents: requests_unread",
    ]
    assert "Connection refused" not in " ".join(notes)  # the kind, never the driver's text
    assert provider_health.status()["providers"] == {}  # Loom's own reads, not a provider


@pytest.mark.asyncio
async def test_an_org_wide_token_that_names_no_org_reads_no_request_counts(monkeypatch) -> None:
    ch = _ch(monkeypatch)

    await handle_ops_incidents(OpsIncidentsInput(org="*"))
    await handle_ops_incidents(OpsIncidentsInput())

    assert ch.statements("sli_minute") == []


def test_any_viewer_polls_it_and_it_reads_no_namespace() -> None:
    op = OPERATIONS_BY_NAME["ops.incidents"]
    assert op.required_role == Role.VIEWER and op.read_only
    assert op.deployment_scoped and op.skip_namespace_authz

"""ops.health's figures that count every org's rows: the capacity class's vectors,
documents and namespaces, each table's rows in `clickhouse_parts` and each worker's
outcome. An org admin of one org among several reads none of them, and gets each check's
status, a detail that names no such figure, and `data.figures` `withheld`. A platform
admin, a caller every org of the namespace directory admits (`every_org_admits`, as
`/v1/admin/workers.status` decides its pass text) and a request with auth off read them
as before. While the orgs or one org's decision cannot be read, they are withheld."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from server.auth import login, scim
from server.auth.jwt import AuthInfo
from server.core import capacity_class as cc
from server.insights.api.models_ops import OpsHealthInput, OpsHealthOutput
from server.insights.app import admin_routes
from server.insights.app import ops as ops_mod
from server.operations.base import Role
from server.settings import settings
from server.workers.status import get_registry
from tests.unit.principals import acting_as, principal

ACME, GLOBEX = "acme", "globex"
# Figures no other test number or bound spells, so a search of the answer finds only them.
DOCUMENTS, NAMESPACES, TABLE_ROWS, EMBEDDED = 412_893, 2_371, 2_750_023, 48_611
NEAR, WITHIN = 8_512_347, 5_127_389


class _CH:
    """Answers the class reading and the parts read; every other statement is empty."""

    def __init__(self, vectors: int) -> None:
        self.vectors = vectors

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "FROM system.parts" in sql and "GROUP BY table" in sql:
            return [{"table": "memory_embeddings", "parts": 12, "rows": TABLE_ROWS}]
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        if "AS class_vectors" not in sql:
            return None
        return {
            "class_vectors": self.vectors,
            "class_documents": DOCUMENTS,
            "class_namespaces": NAMESPACES,
        }


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Two orgs, a class of 10m, one worker that counted and one with a failure streak;
    the org's own counts are out of this file's scope, so they are not counted."""
    import server.core.ch as _ch

    async def not_counted(org: str) -> tuple[str, str]:
        return "not_permitted", ""

    monkeypatch.setattr(ops_mod, "org_whole_read", not_counted)
    monkeypatch.setattr(settings, "capacity_class", "10m")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(_ch, "get_client", lambda: _CH(NEAR))
    _orgs(monkeypatch, ACME, GLOBEX)
    registry = get_registry()
    registry.reset()
    registry.record_success(
        "embedding_worker", duration_ms=7, outcome={"embedded": EMBEDDED, "idle": False}
    )
    registry.record_failure("knowledge_gaps", duration_ms=3, exc=RuntimeError("away"))
    yield
    registry.reset()


def _orgs(
    monkeypatch: pytest.MonkeyPatch,
    *orgs: str,
    refused: tuple[str, ...] = (),
    unreadable: str = "",
) -> None:
    """The namespace directory holds `orgs`; SCIM refuses the caller in `refused`, and
    cannot tell in `unreadable` ('*': the directory itself cannot be read)."""

    async def directory_orgs(**_: Any) -> list[str]:
        if unreadable == "*":
            raise OSError("ClickHouse is unreachable")
        return list(orgs)

    async def refuses(auth: Any, *, org: str | None = None) -> bool:
        if org is not None and org == unreadable:
            raise login.SignInUnavailable("provisioning is unavailable")
        return org in refused

    monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", directory_orgs)
    monkeypatch.setattr(scim, "refuses_auth", refuses)


def _org_admin(org: str = ACME) -> AuthInfo:
    return principal(Role.ORG_ADMIN, org=org, namespaces=("*",), service_account=False)


def _platform_admin() -> AuthInfo:
    return principal(Role.PLATFORM_ADMIN, org="ops", namespaces=("*",), service_account=False)


def _health(auth: AuthInfo | None) -> OpsHealthOutput:
    with acting_as(auth):
        return asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org=ACME)))


def _auth_off(monkeypatch: pytest.MonkeyPatch) -> OpsHealthOutput:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    out = _health(None)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    return out


def _figures(out: OpsHealthOutput) -> dict[str, Any]:
    """The three checks whose figures count every org's rows, and the worker rows."""
    checks = {c.name: c.model_dump() for c in out.checks}
    shown = {name: checks[name] for name in ("capacity_class", "clickhouse_parts", "workers")}
    return {**shown, "worker_status": out.worker_status}


def _assert_withheld(out: OpsHealthOutput, vectors: int) -> None:
    """No figure that counts another org's rows, in a check or a worker row, and each
    check's status and the readiness reason's words kept."""
    j = cc.judge("10m", cc.Observed(vectors, DOCUMENTS, NAMESPACES))
    checks = {c.name: c for c in out.checks}
    cap, parts, workers = checks["capacity_class"], checks["clickhouse_parts"], checks["workers"]
    text = json.dumps([cap.model_dump(), parts.model_dump(), workers.model_dump()])
    assert j.share is not None
    figures = [vectors, DOCUMENTS, NAMESPACES, TABLE_ROWS, round(j.share, 4)]
    for figure in figures:
        assert str(figure) not in text and f"{figure:,}" not in text, figure
    assert f"{cc.percent(j.share)}%" not in text

    warns = cc.warns(j)
    assert cap.status == ("warn" if warns else "ok")
    assert cap.data["figures"] == "withheld" and "withheld" in cap.detail
    assert {cap.data[k] for k in ("share", "vectors", "documents", "namespaces")} == {None}
    assert (cap.data["class"], cap.data["state"]) == ("10m", j.state)
    assert cap.data["slos"] == cc.marks(j) and cap.data["classes"] == cc.summary(j)["classes"]
    # Past 80% the readiness reason, which any caller reads, names the bound and the run.
    assert cap.data["bound_used"] == ("vectors" if warns else None)
    assert cap.data["next_run"] == (cc.next_run(j) if warns else "")
    assert cap.repair == (cc.next_run(j) if warns else "")
    if warns:
        assert cc.warning(j) in cap.detail

    assert parts.status == "ok" and parts.data["figures"] == "withheld"
    assert parts.data["top_tables"] == [{"table": "memory_embeddings", "parts": 12}]
    assert "withheld" in parts.detail

    assert workers.status == "warn" and "withheld" in workers.detail
    assert workers.data == {"failed_workers": ["knowledge_gaps"], "figures": "withheld"}
    embedded = out.worker_status["embedding_worker"]
    assert "last_outcome" not in embedded and embedded["total_runs"] == 1
    gaps = out.worker_status["knowledge_gaps"]
    assert (gaps["last_error_kind"], gaps["consecutive_failures"]) == ("RuntimeError", 1)


@pytest.mark.parametrize("vectors", [NEAR, WITHIN], ids=["near_bound", "within"])
def test_an_org_admin_of_one_org_among_several_reads_no_figure_of_the_others(
    monkeypatch: pytest.MonkeyPatch, vectors: int
) -> None:
    """Fails when an org admin of one org, in a deployment that holds another, reads the
    deployment's vectors, documents or namespaces, a table's rows or a worker's outcome,
    or when the withheld answer changes a check's status."""
    import server.core.ch as _ch

    monkeypatch.setattr(_ch, "get_client", lambda: _CH(vectors))
    out = _health(_org_admin())
    _assert_withheld(out, vectors)
    whole = _auth_off(monkeypatch)
    assert [(c.name, c.status) for c in out.checks] == [(c.name, c.status) for c in whole.checks]
    assert out.overall == whole.overall


@pytest.mark.parametrize("caller", ["org admin of the one org", "platform admin"])
def test_a_caller_every_org_admits_or_a_platform_admin_reads_every_figure(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """Fails when the figures are cut for an org admin in a deployment of its org alone,
    or for a platform admin that an org refuses."""
    if caller == "platform admin":
        _orgs(monkeypatch, ACME, GLOBEX, refused=(GLOBEX,))
        auth = _platform_admin()
    else:
        _orgs(monkeypatch, ACME)
        auth = _org_admin()
    assert _figures(_health(auth)) == _figures(_auth_off(monkeypatch))


def test_with_auth_off_the_answer_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when auth off cuts a figure or marks one withheld, or reads the directory."""

    async def unread(**_: Any) -> list[str]:
        raise AssertionError("the directory is not read with auth off")

    monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", unread)
    out = _figures(_auth_off(monkeypatch))
    j = cc.judge("10m", cc.Observed(NEAR, DOCUMENTS, NAMESPACES))
    cap = out["capacity_class"]
    assert (cap["detail"], cap["data"]) == (cc.detail(j), cc.summary(j))
    assert out["clickhouse_parts"]["data"]["top_tables"] == [
        {"table": "memory_embeddings", "parts": 12, "rows": TABLE_ROWS}
    ]
    assert out["workers"]["data"] == {"failed_workers": ["knowledge_gaps"]}
    embedded = out["worker_status"]["embedding_worker"]["last_outcome"]
    assert embedded == {"embedded": EMBEDDED, "idle": False}


@pytest.mark.parametrize("unread", ["the directory", "one decision"])
def test_the_figures_are_withheld_while_the_orgs_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, unread: str
) -> None:
    """Fails when an org list or an org's decision that cannot be read serves a figure, or
    fails the health answer, or leaves the log without the class of what failed."""
    _orgs(monkeypatch, ACME, unreadable="*" if unread == "the directory" else ACME)
    with caplog.at_level(logging.WARNING):
        out = _health(_org_admin())
    _assert_withheld(out, NEAR)
    assert ("OSError" if unread == "the directory" else "BackendUnavailableError") in caplog.text


def test_with_no_class_admitted_the_withheld_answer_names_no_class_the_size_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a withheld answer with no class declared names the first class whose
    bounds the deployment does not exceed, which tells its size past 10m's bounds."""
    import server.core.ch as _ch

    monkeypatch.setattr(settings, "capacity_class", "")
    monkeypatch.setattr(_ch, "get_client", lambda: _CH(80_000_000))
    cap = next(c for c in _health(_org_admin()).checks if c.name == "capacity_class")
    assert (cap.status, cap.repair) == ("ok", "")
    assert cap.detail == f"{cc.NONE_ADMITTED}; {ops_mod.FIGURES_WITHHELD}"
    assert (cap.data["state"], cap.data["next_class"], cap.data["next_run"]) == (
        "none_admitted",
        None,
        "",
    )


def test_a_request_with_no_principal_while_auth_is_on_reads_no_figure() -> None:
    """Fails when a request that carries no principal under auth on reads the figures, as
    `every_org_admits`, which reads no principal as auth off, would serve them."""
    _assert_withheld(_health(None), NEAR)

"""ops.health's figures that count every org's rows: the capacity class's vectors,
documents and namespaces, each table's parts and rows and each failed merge's count in
`clickhouse_parts` (a table partitioned by org or namespace holds a part per partition
and merges each partition apart) and each worker's outcome.
An org admin of one org among several reads none of them, and gets each check's status,
a detail that names no such figure, and `data.figures` `withheld`. So does a caller that
reads part of its org, where the figures of a deployment with one org are that org's. A
platform admin, a caller that reads its org whole and that every org of the namespace
directory admits (`every_org_admits`, as `/v1/admin/workers.status` decides its pass
text) and any request with auth off read them. While the org's reach, the orgs or one
org's decision cannot be read, they are withheld."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, login, scim
from server.auth.jwt import AuthInfo
from server.core import capacity_class as cc
from server.core import label_scope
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
# `chunk_vectors` is partitioned by (org, namespace, embedding_model): a part for each
# namespace that holds documents, more in all than 90% of one partition's limit, 2 in its
# fullest partition, and far from the table's limit.
CHUNK_PARTS, CHUNK_ROWS = 2_819, 7_340_117
# A merge that fails on every partition of `chunk_vectors`: its count follows them.
FAILED_MERGE = {
    "table": "chunk_vectors",
    "failures": 1_877,
    "error_code": 241,
    "merge_reason": "RegularMerge",
    "last_failure": "2026-09-20 09:43:12",
}


class _CH:
    """Answers the class reading, the parts read, whose fullest partition holds `hot` parts
    and whose `chunk_vectors` holds `chunk_parts` in all, and the failed merges; every
    other statement is empty."""

    def __init__(
        self,
        vectors: int,
        hot: int = 12,
        chunk_parts: int = CHUNK_PARTS,
        failed: tuple[dict[str, Any], ...] = (),
    ) -> None:
        self.vectors = vectors
        self.hot = hot
        self.chunk_parts = chunk_parts
        self.failed = failed

    def parts(self) -> list[dict[str, Any]]:
        """The parts read's rows, the fullest partition first."""
        return [
            {
                "table": "memory_embeddings",
                "partition_parts": self.hot,
                "parts": self.hot,
                "rows": TABLE_ROWS,
            },
            {
                "table": "chunk_vectors",
                "partition_parts": 2,
                "parts": self.chunk_parts,
                "rows": CHUNK_ROWS,
            },
        ]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "FROM system.parts" in sql and "GROUP BY table" in sql:
            return self.parts()
        if "FROM system.tables" in sql and "parts_to_throw_insert" in sql:
            # each table's insert limits at the engine's defaults
            return [
                {"table": t, "engine": "MergeTree", "plain_throw": 3000, "plain_total": 100_000}
                for t in (params or {})["tables"]
            ]
        if "FROM system.part_log" in sql:
            return [dict(row) for row in self.failed]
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
    """Two orgs, a class of 10m, a caller that reads its org whole, no labelled row, one
    worker that counted and one with a failure streak."""
    import server.core.ch as _ch

    _reach(monkeypatch, "read")
    monkeypatch.setattr(ops_mod, "_LIMITS", {})  # no insert limit kept from another case
    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", AsyncMock(return_value=False))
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


def _reach(monkeypatch: pytest.MonkeyPatch, read: str) -> list[str]:
    """`org_whole_read` answering `read`; the orgs it is asked of."""
    asked: list[str] = []

    async def whole(org: str) -> tuple[str, str]:
        asked.append(org)
        return read, ""

    monkeypatch.setattr(ops_mod, "org_whole_read", whole)
    return asked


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


def _health(auth: AuthInfo | None, namespace: str | None = None) -> OpsHealthOutput:
    with acting_as(auth):
        inp = OpsHealthInput(org=ACME, namespace=namespace)
        return asyncio.run(ops_mod.handle_ops_health(inp))


def _auth_off(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo | None = None, namespace: str | None = None
) -> OpsHealthOutput:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    out = _health(auth, namespace)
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
    figures = [vectors, DOCUMENTS, NAMESPACES, TABLE_ROWS, CHUNK_PARTS, CHUNK_ROWS]
    for figure in [*figures, round(j.share, 4)]:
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

    assert parts.status == "ok" and parts.repair == ""
    assert parts.data == {
        "failed_merges": [],
        "part_log": "read",
        "limits_read": True,
        "figures": "withheld",
    }
    assert parts.detail == (
        "every partition holds fewer than half of its parts_to_throw_insert, and every table "
        "fewer than half of its max_parts_in_total, the active parts at which inserts are "
        "refused; "
        f"{ops_mod.FIGURES_WITHHELD}"
    )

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
    deployment's vectors, documents or namespaces, a table's parts or rows (an
    org-partitioned table's parts count its namespaces) or a worker's outcome, or when the
    withheld answer changes a check's status."""
    import server.core.ch as _ch

    monkeypatch.setattr(_ch, "get_client", lambda: _CH(vectors))
    out = _health(_org_admin())
    _assert_withheld(out, vectors)
    whole = _auth_off(monkeypatch)
    assert [(c.name, c.status) for c in out.checks] == [(c.name, c.status) for c in whole.checks]
    assert out.overall == whole.overall


@pytest.mark.parametrize(
    ("hot", "chunk_parts", "status", "table"),
    [
        (1_611, CHUNK_PARTS, "warn", "memory_embeddings"),
        (2_803, CHUNK_PARTS, "fail", "memory_embeddings"),
        (12, 61_234, "warn", "chunk_vectors"),
        (12, 93_417, "fail", "chunk_vectors"),
    ],
    ids=["partition-warn", "partition-fail", "table-warn", "table-fail"],
)
def test_a_withheld_parts_check_keeps_its_status_and_repair_and_names_no_count(
    monkeypatch: pytest.MonkeyPatch, hot: int, chunk_parts: int, status: str, table: str
) -> None:
    """Fails when a partition near parts_to_throw_insert, or a table near
    max_parts_in_total, changes the withheld check's status or repair, or when its detail
    or data names a part count; the detail names the table, the limit it nears and, past
    90% of it, that it reached that share."""
    import server.core.ch as _ch

    monkeypatch.setattr(_ch, "get_client", lambda: _CH(NEAR, hot=hot, chunk_parts=chunk_parts))
    parts = next(c for c in _health(_org_admin()).checks if c.name == "clickhouse_parts")
    shown = _figures(_auth_off(monkeypatch))["clickhouse_parts"]
    assert parts.status == shown["status"] == status
    assert parts.repair == shown["repair"] != ""
    assert str(hot if table == "memory_embeddings" else chunk_parts) in shown["detail"]
    assert parts.data == {
        "failed_merges": [],
        "part_log": "read",
        "limits_read": True,
        "figures": "withheld",
    }
    assert f"loom.{table}" in parts.detail and "withheld" in parts.detail
    limit = "3000" if table == "memory_embeddings" else "100000 active parts in one table"
    share = "has reached 90% of the" if status == "fail" else "holds more than half of the"
    assert f"{share} {limit}" in parts.detail
    for figure in (hot, chunk_parts, TABLE_ROWS, CHUNK_ROWS):
        assert str(figure) not in parts.detail


def test_a_withheld_failed_merge_names_its_table_and_error_code_and_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller not shown the figures reads how many merges failed, which on a
    table partitioned by namespace follows the partitions that merge, or when the withheld
    check loses its status, the failed merge's table, error code and time, or its repair."""
    import server.core.ch as _ch

    monkeypatch.setattr(_ch, "get_client", lambda: _CH(NEAR, failed=(FAILED_MERGE,)))
    parts = next(c for c in _health(_org_admin()).checks if c.name == "clickhouse_parts")
    shown = _figures(_auth_off(monkeypatch))["clickhouse_parts"]
    assert parts.status == shown["status"] == "fail"
    assert parts.repair == shown["repair"] and "part_log" in parts.repair
    assert shown["detail"] == "1877 failed merges on loom.chunk_vectors in 15 min (error code 241)"
    assert shown["data"]["failed_merges"] == [FAILED_MERGE]
    kept = {k: v for k, v in FAILED_MERGE.items() if k != "failures"}
    assert parts.data == {
        "failed_merges": [kept],
        "part_log": "read",
        "limits_read": True,
        "figures": "withheld",
    }
    assert "1877" not in json.dumps(parts.model_dump())
    assert parts.detail == (
        f"merges on loom.chunk_vectors are failing (error code 241); {ops_mod.FIGURES_WITHHELD}"
    )


@pytest.mark.parametrize("caller", ["org admin of the one org", "platform admin"])
def test_a_caller_every_org_admits_or_a_platform_admin_reads_every_figure(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """Fails when the figures are cut for an org admin that reads the whole of the one org
    of the deployment, or for a platform admin that an org refuses."""
    if caller == "platform admin":
        _orgs(monkeypatch, ACME, GLOBEX, refused=(GLOBEX,))
        auth = _platform_admin()
    else:
        _orgs(monkeypatch, ACME)
        auth = _org_admin()
    assert _figures(_health(auth)) == _figures(_auth_off(monkeypatch))


@pytest.mark.parametrize("read", ["not_permitted", "unread"])
@pytest.mark.parametrize("namespace", [None, "team"])
def test_a_caller_that_reads_part_of_the_one_org_reads_no_figure(
    monkeypatch: pytest.MonkeyPatch, read: str, namespace: str | None
) -> None:
    """Fails when an org admin of the one org that a restricted namespace is hidden from, or
    whose reach could not be read, reads the org's totals, from which it could subtract the
    namespaces it reads; with a namespace named, the org's reach is read all the same."""
    _orgs(monkeypatch, ACME)
    asked = _reach(monkeypatch, read)
    monkeypatch.setattr(authz, "check_authorized", AsyncMock())
    _assert_withheld(_health(_org_admin(), namespace), NEAR)
    assert asked == [ACME]


def test_a_caller_naming_a_namespace_that_reads_the_one_org_whole_reads_every_figure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when naming a namespace cuts the figures for an org admin that reads the whole
    of the one org of the deployment."""
    _orgs(monkeypatch, ACME)
    monkeypatch.setattr(authz, "check_authorized", AsyncMock())
    out = _figures(_health(_org_admin(), "team"))
    assert out == _figures(_auth_off(monkeypatch, namespace="team"))
    assert "figures" not in out["clickhouse_parts"]["data"]


@pytest.mark.parametrize("labels", ["possible", "unread"])
def test_a_caller_of_the_one_org_reads_no_figure_where_the_org_may_hold_labelled_rows(
    monkeypatch: pytest.MonkeyPatch, labels: str
) -> None:
    """Fails when an org admin that reads the whole of the one org reads its totals while
    the org may hold rows its labels hide, which no label scope cuts from part metadata, or
    while that cannot be told."""
    _orgs(monkeypatch, ACME)
    held = AsyncMock(return_value=True)
    if labels == "unread":
        held = AsyncMock(side_effect=OSError("label state unread"))
    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", held)
    _assert_withheld(_health(_org_admin()), NEAR)
    held.assert_awaited_once_with(ACME)


def test_with_auth_off_the_answer_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when auth off cuts a figure or marks one withheld, or reads the directory."""

    async def unread(**_: Any) -> list[str]:
        raise AssertionError("the directory is not read with auth off")

    monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", unread)
    out = _figures(_auth_off(monkeypatch))
    j = cc.judge("10m", cc.Observed(NEAR, DOCUMENTS, NAMESPACES))
    cap = out["capacity_class"]
    assert (cap["detail"], cap["data"]) == (cc.detail(j), cc.summary(j))
    parts = out["clickhouse_parts"]
    assert parts["data"]["top_tables"] == _CH(NEAR).parts()
    # An org-partitioned table of more parts in all than 90% of one partition's limit,
    # with no partition near it and far from the table's limit.
    assert parts["status"] == "ok"
    assert parts["detail"] == (
        "max active parts in one partition of a loom table = 12 (loom.memory_embeddings, "
        f"inserts refused at 3000), in one table = {CHUNK_PARTS} (loom.chunk_vectors, inserts "
        "refused at 100000)"
    )
    assert out["workers"]["data"] == {"failed_workers": ["knowledge_gaps"]}
    embedded = out["worker_status"]["embedding_worker"]["last_outcome"]
    assert embedded == {"embedded": EMBEDDED, "idle": False}


def test_with_auth_off_a_token_reads_every_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when auth off judges the token a request sends: an org admin of one org among
    several reads what a request without a token reads, and no directory is read."""

    async def unread(**_: Any) -> list[str]:
        raise AssertionError("the directory is not read with auth off")

    monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", unread)
    with_token = _figures(_auth_off(monkeypatch, _org_admin()))
    assert with_token == _figures(_auth_off(monkeypatch))
    assert "figures" not in with_token["capacity_class"]["data"]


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
    assert (cap.data["state"], cap.data["next_class"], cap.data["next_run"]) == (
        "none_admitted",
        None,
        "",
    )
    assert cap.detail == f"{cc.NONE_ADMITTED}; {ops_mod.FIGURES_WITHHELD}"


def test_a_request_with_no_principal_while_auth_is_on_reads_no_figure() -> None:
    """Fails when a request that carries no principal under auth on reads the figures, as
    `every_org_admits`, which reads no principal as auth off, would serve them."""
    _assert_withheld(_health(None), NEAR)

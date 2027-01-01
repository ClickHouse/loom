"""The fault gate's content profile on the content scale ladder's kept services
(scripts/gates/testsupport/fault_gate/kept.py): the shards are databases of the run on the
kept writer service, whose Cloud service backs them up; the gate and its own stores take
the run's ClickHouse user; the servers get a key that views the services and never the
ladder's key; setup starts no backup store or shard container; and the target refuses to
start without its services, its key or the run's user."""

from __future__ import annotations

import json
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import content_scale_hosted as hosted
from scripts.gates import fault_gate
from scripts.gates.testsupport.fault_gate import census, kept
from scripts.gates.testsupport.fault_gate.deployment import (
    COMPOSE,
    GateError,
    PostgresDeployment,
)
from scripts.gates.testsupport.fault_gate.kept import KeptDeployment

WRITER = "writer.example.invalid:8443"
SEARCH = "search.example.invalid:8443"
RESULTS = {
    "kept": {
        "cloud_org": "org 1",
        "services": ["search-id", "writer-id"],
        "writer": WRITER,
        "search": SEARCH,
        "database": "content_ladder",
    }
}


def _https(endpoint: str) -> dict[str, Any]:
    host, _, port = endpoint.rpartition(":")
    return {"protocol": "https", "host": host, "port": int(port)}


class Cloud:
    """The Cloud API's reads of the kept services, each path it was asked."""

    def __init__(self) -> None:
        self.services = {
            "search-id": {"state": "running", "endpoints": [_https(SEARCH)]},
            "writer-id": {
                "state": "running",
                "endpoints": [
                    {"protocol": "nativesecure", "host": "writer.example.invalid", "port": 9440},
                    _https(WRITER),
                ],
            },
        }
        self.paths: list[str] = []
        self.transport = httpx.MockTransport(self.answer)

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.raw_path.decode()
        self.paths.append(path)
        prefix = "/v1/organizations/org%201/services/"
        assert path.startswith(prefix), path
        return httpx.Response(200, json={"result": self.services[path.removeprefix(prefix)]})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_CONTENT_CLOUD_API_KEY", "view-id:view-secret")
    monkeypatch.setenv("LOOM_CH_USER", "ladder")
    monkeypatch.setenv("LOOM_CH_PASSWORD", "ladder-secret")


@pytest.fixture
def cloud() -> Cloud:
    return Cloud()


@pytest.fixture
def deployment(env: None, cloud: Cloud, tmp_path: Path) -> Iterator[KeptDeployment]:
    d = KeptDeployment("r1", tmp_path, RESULTS, cloud.transport)
    try:
        yield d
    finally:
        d._sampling = False
        d.embedder.stop()
        shutil.rmtree(d.tls, ignore_errors=True)


def test_the_writer_service_is_the_kept_one_whose_endpoints_name_it(cloud: Cloud) -> None:
    services = ["search-id", "writer-id"]
    key = ("view-id", "view-secret")
    assert kept.writer_service("org 1", services, key, WRITER, cloud.transport) == "writer-id"
    assert cloud.paths[-1] == "/v1/organizations/org%201/services/writer-id"
    with pytest.raises(GateError, match="no kept service serves the writer"):
        kept.writer_service("org 1", services, key, "elsewhere.invalid:8443", cloud.transport)


def test_setup_starts_no_store_of_the_shards_and_checks_the_run_s_user_on_both_services(
    deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        deployment,
        "command",
        lambda endpoint, sql: reached.append((deployment.ch_user, endpoint, sql)),
    )
    monkeypatch.setattr(deployment, "run", lambda argv, **kw: pytest.fail(f"ran {argv}"))
    monkeypatch.setattr(PostgresDeployment, "setup", lambda self: {"setup": 1.0})

    times = deployment.setup()

    assert set(times) == {"setup", "shards"}
    assert reached == [("ladder", WRITER, "SELECT 1"), ("ladder", SEARCH, "SELECT 1")]
    assert deployment.containers == [deployment.primary, deployment.standby]
    targets = deployment.shard_targets()
    assert targets["pooled-1"] == {
        "writer": WRITER,
        "search": SEARCH,
        "database": "fg_r1_pooled_1",
        "cloud_service": "writer-id",
    }
    assert sorted(t["database"] for t in targets.values()) == [
        "fg_r1_dedicated",
        "fg_r1_pooled_1",
        "fg_r1_pooled_2",
    ]


def test_setup_refuses_a_service_the_run_s_user_does_not_reach(
    deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(endpoint: str, sql: str) -> None:
        if endpoint == SEARCH:
            raise ConnectionError("authentication failed")

    monkeypatch.setattr(deployment, "command", refused)
    monkeypatch.setattr(PostgresDeployment, "setup", lambda self: pytest.fail("stores started"))

    with pytest.raises(GateError, match=f"user ladder reaches no service at {SEARCH}"):
        deployment.setup()


def test_the_servers_take_the_run_s_user_and_the_view_key_but_never_the_ladder_s_key(
    deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_LADDER_CLOUD_KEY_ID", "admin-id")
    monkeypatch.setenv("LOOM_LADDER_CLOUD_KEY_SECRET", "admin-secret")

    env = deployment.base_env()

    assert (env["LOOM_CH_USER"], env["LOOM_CH_PASSWORD"]) == ("ladder", "ladder-secret")
    assert env["LOOM_CONTENT_CLOUD_API_KEY"] == "view-id:view-secret"
    assert env["LOOM_CONTENT_CLOUD_ORGANIZATION"] == "org 1"
    assert not {"LOOM_LADDER_CLOUD_KEY_ID", "LOOM_LADDER_CLOUD_KEY_SECRET", "LOOM_CH_SECURE"} & set(
        env
    )
    assert kept.LADDER_KEY == hosted.CLOUD_KEY


def test_the_gate_s_own_replicas_take_the_run_s_user(
    deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[dict[str, str]] = []
    monkeypatch.setattr(deployment, "run", lambda argv, env, timeout: ran.append(env))
    deployment.compose("up", "-d")
    [env] = ran
    assert (env["LOOM_REPLICAS_CH_USER"], env["LOOM_REPLICAS_CH_PASSWORD"]) == (
        "ladder",
        "ladder-secret",
    )
    # The replicas read each other as that user too: no config they mount names the dev
    # login, which a run's user would not have.
    mounts = re.findall(r"- \./(\S+\.xml):/etc/clickhouse-server/", COMPOSE.read_text())
    assert "clickhouse-replicas/replica.xml" in mounts
    for mount in mounts:
        config = (COMPOSE.parent / mount).read_text()
        assert "loomdev" not in config and ">loom<" not in config, mount


def test_the_kept_target_reads_no_shard_itself(deployment: KeptDeployment) -> None:
    assert deployment.search_reads() == ([], [])
    with pytest.raises(GateError, match="reads no shard"):
        deployment.plant_cold_read()


@pytest.mark.parametrize("reached", [True, False])
def test_teardown_drops_the_run_s_databases_once_setup_reached_the_services(
    reached: bool, deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(deployment, "command", lambda endpoint, sql: dropped.append(sql))
    monkeypatch.setattr(PostgresDeployment, "teardown", lambda self: None)
    deployment.cloud_service = "writer-id" if reached else ""

    deployment.teardown()

    expected = [
        f"DROP DATABASE IF EXISTS fg_r1_{s} SYNC" for s in ("pooled_1", "pooled_2", "dedicated")
    ]
    assert dropped == (expected if reached else [])


@pytest.mark.parametrize(
    ("results", "unset", "refusal"),
    [
        ({}, "", "--results names no kept services"),
        (RESULTS, "LOOM_CONTENT_CLOUD_API_KEY", "set LOOM_CONTENT_CLOUD_API_KEY"),
        (RESULTS, "LOOM_CH_PASSWORD", "set LOOM_CH_USER and LOOM_CH_PASSWORD"),
    ],
    ids=["no-kept-services", "no-key", "no-user"],
)
@pytest.mark.usefixtures("env")
def test_the_kept_target_refuses_to_start_without_its_services_key_or_user(
    results: dict[str, Any],
    unset: str,
    refusal: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if unset:
        monkeypatch.delenv(unset)
    monkeypatch.setattr(census, "check", lambda root: [])
    monkeypatch.setattr(fault_gate, "sign_as_the_servers", lambda: None)
    path = tmp_path / "h1.json"
    path.write_text(json.dumps(results))
    argv = ["fault_gate", "--target", "kept", "--results", str(path), "--out", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)

    assert fault_gate.main() == 2
    assert refusal in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [["--target", "kept"], ["--target", "kept", "--results", "h1.json", "--self-check"]],
    ids=["no-results", "self-check"],
)
def test_the_kept_target_takes_results_and_no_self_check(
    argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["fault_gate", *argv, "--out", str(tmp_path)])
    with pytest.raises(SystemExit) as refused:
        fault_gate.main()
    assert refused.value.code == 2
    assert "--target kept runs the content profile" in capsys.readouterr().err

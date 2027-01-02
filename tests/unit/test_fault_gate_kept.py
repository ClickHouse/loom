"""The fault gate's content profile on the content scale ladder's kept services
(scripts/gates/testsupport/fault_gate/kept.py): the shards are databases of the run on the
kept writer service, whose Cloud service backs them up; the gate takes the run's ClickHouse
user and adds it to its own replicas, which start with the dev user and log in to each other
as the run's; the servers get a key that views the services and never the ladder's key;
setup starts no backup store or shard container; and the target refuses to start without its
services, its key or the run's user."""

from __future__ import annotations

import json
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import clickhouse_connect
import httpx
import pytest
import yaml

from bench import content_scale_hosted as hosted
from scripts.gates import fault_gate
from scripts.gates.testsupport.fault_gate import census, kept
from scripts.gates.testsupport.fault_gate import deployment as deployment_module
from scripts.gates.testsupport.fault_gate.deployment import (
    CH_PASSWORD,
    CH_PORTS,
    CH_USER,
    COMPOSE,
    GateError,
    PostgresDeployment,
    ReplicatedDeployment,
)
from scripts.gates.testsupport.fault_gate.kept import KeptDeployment
from tests.integration._replicated_database import CREATE_DATABASE

WRITER = "writer.example.invalid:8443"
SEARCH = "search.example.invalid:8443"
RESULTS = {
    "kept": {
        "cloud_org": "org 1",
        # Each service's price an hour, as the run records them.
        "services": {"search-id": 4.0, "writer-id": 5.0},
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
    # Matched as the run matched it, by the host's first DNS label: a private link host,
    # which the Cloud API's endpoints do not list, shares it on another port.
    private = "writer.vpce.example.invalid:9440"
    assert kept.writer_service("org 1", services, key, private, cloud.transport) == "writer-id"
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


class Client:
    """clickhouse_connect's client: each statement, with the login it ran as."""

    def __init__(self, ran: list[tuple[Any, ...]], port: int, username: str, password: str):
        self.ran, self.login = ran, (port, username, password)

    def command(self, sql: str, parameters: dict[str, str] | None = None) -> None:
        self.ran.append((*self.login, sql, parameters))

    def close(self) -> None:
        pass


@pytest.mark.parametrize("dev_user", [False, True], ids=["run-user", "dev-user"])
def test_the_gate_s_own_replicas_get_the_run_s_user_before_its_databases(
    dev_user: bool, deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        clickhouse_connect,
        "get_client",
        lambda host, port, username, password: Client(ran, port, username, password),
    )
    monkeypatch.setattr(deployment_module, "answers", lambda port: False)
    monkeypatch.setattr(deployment, "compose", lambda *args, timeout: ran.append(args))
    if dev_user:
        deployment.ch_user, deployment.ch_password = CH_USER, CH_PASSWORD

    ReplicatedDeployment.start_clickhouse(deployment)

    run = (deployment.ch_user, deployment.ch_password)
    expected: list[tuple[Any, ...]] = [("up", "-d", "--wait")]
    for port in CH_PORTS:
        if not dev_user:
            add = "CREATE USER `ladder` IDENTIFIED BY {password:String}"
            grant = "GRANT CURRENT GRANTS ON *.* TO `ladder` WITH GRANT OPTION"
            expected += [
                (port, CH_USER, CH_PASSWORD, add, {"password": "ladder-secret"}),
                (port, CH_USER, CH_PASSWORD, grant, None),
            ]
        expected += [
            (port, *run, CREATE_DATABASE.format(db=db), None) for db in ("loom", "loom_telemetry")
        ]
    assert ran == expected


def _mounted_configs() -> dict[str, ElementTree.Element]:
    """Each config file the replicas mount, by its path in the compose file."""
    compose = yaml.safe_load(COMPOSE.read_text())
    mounts = [v.split(":")[0] for v in compose["x-replica-volumes"]]
    return {
        m: ElementTree.parse(COMPOSE.parent / m).getroot() for m in mounts if m.endswith(".xml")
    }


def test_the_replicas_start_with_the_dev_user_a_replicated_database_reads_them_as() -> None:
    env = yaml.safe_load(COMPOSE.read_text())["x-replica-env"]
    bootstrap = env["CLICKHOUSE_USER"]
    assert (bootstrap, env["CLICKHOUSE_PASSWORD"]) == (CH_USER, CH_PASSWORD)
    configs = _mounted_configs()
    assert "../deploy/clickhouse-config/nlp_user_settings.xml" in configs
    assert "./clickhouse-replicas/replica.xml" in configs
    logins = []
    for path, root in configs.items():
        # The image's setup gives its password to CLICKHOUSE_USER alone: a server with
        # another user declared without one refuses to start.
        for user in root.findall("users/*"):
            assert user.tag == bootstrap or user.find("password") is not None, (path, user.tag)
        for collection in root.findall("named_collections/*"):
            login = collection.findtext("cluster_username"), collection.findtext("cluster_password")
            logins.append(login)
    # A Replicated database reads the replicas as that user, which they have from the start.
    assert logins == [(CH_USER, CH_PASSWORD)]


def _cluster_logins(host_env: dict[str, str]) -> list[tuple[str | None, str | None]]:
    """The login of each replica of the `default` cluster, as a replica reads it from its
    config and its environment, the compose file's under `host_env`."""
    env = yaml.safe_load(COMPOSE.read_text())["x-replica-env"]
    # ${VAR:-default}, as compose substitutes it.
    container = {
        name: re.sub(r"\$\{(\w+):-([^}]*)\}", lambda m: host_env.get(m[1]) or m[2], str(value))
        for name, value in env.items()
    }

    def value(element: ElementTree.Element | None) -> str | None:
        if element is None:
            return None
        name = element.get("from_env")
        return container.get(name) if name else element.text

    return [
        (value(replica.find("user")), value(replica.find("password")))
        for root in _mounted_configs().values()
        for replica in root.findall("remote_servers/default/shard/replica")
    ]


@pytest.mark.parametrize("dev_user", [False, True], ids=["run-user", "dev-user"])
def test_a_replica_runs_a_read_the_other_sends_it_as_the_run_s_user(
    dev_user: bool, deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A replica runs a read the other sends it as the `default` cluster's login, and
    # `loom cell attach` refuses a host that runs its reads as another user than its own.
    ran: list[dict[str, str]] = []
    monkeypatch.setattr(deployment, "run", lambda argv, env, timeout: ran.append(env))
    if dev_user:
        deployment.ch_user, deployment.ch_password = CH_USER, CH_PASSWORD

    deployment.compose("up", "-d", "--wait")

    [env] = ran
    run = (deployment.ch_user, deployment.ch_password)
    assert _cluster_logins(env) == [run, run]


def test_a_stack_started_without_the_gate_logs_in_as_the_dev_user() -> None:
    # As the integration cases start it: compose sees neither cluster login variable.
    assert _cluster_logins({}) == [(CH_USER, CH_PASSWORD)] * 2


def test_the_cell_attaches_with_the_dev_and_the_run_s_user_allowed(
    deployment: KeptDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(deployment, "loom", lambda *args, **kw: ran.append(args))
    monkeypatch.setattr(deployment, "start_server", lambda name, cell=True: None)
    monkeypatch.setattr(deployment, "stop_server", lambda name: None)
    monkeypatch.setattr(deployment, "operator_env", lambda: {})
    deployment.cell_sha = "sha"
    deployment.facts["window_s"] = 0

    deployment._prepare_and_attach()

    attach = ran[-1]
    assert attach[:2] == ("cell", "attach")
    allowed = [attach[i + 1] for i, arg in enumerate(attach) if arg == "--ch-allow-user"]
    assert allowed == ["ladder", CH_USER]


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
    ("results", "changed", "refusal"),
    [
        ({}, {}, "--results names no kept services"),
        (RESULTS, {"LOOM_CONTENT_CLOUD_API_KEY": None}, "set LOOM_CONTENT_CLOUD_API_KEY"),
        (RESULTS, {"LOOM_CH_PASSWORD": None}, "set LOOM_CH_USER and LOOM_CH_PASSWORD"),
        (RESULTS, {"LOOM_CH_USER": CH_USER}, "cannot give another password"),
    ],
    ids=["no-kept-services", "no-key", "no-user", "dev-user-named"],
)
@pytest.mark.usefixtures("env")
def test_the_kept_target_refuses_to_start_without_its_services_key_or_user(
    results: dict[str, Any],
    changed: dict[str, str | None],
    refusal: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in changed.items():
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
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

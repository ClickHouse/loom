"""The content tier of CI's integration-postgres job
(docs/development/testing.md#the-content-tier): its steps, its servers' settings and
`dev/ci_content_tier.py`'s move of the batch log."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from dev import ci_content_tier
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
JOB = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"][
    "integration-postgres"
]
STEPS: list[dict[str, Any]] = JOB["steps"]
SMOKE = "tests/integration/test_content_tier_pg.py"
LISTENER = ("LOOM_CONTENT_WRITER_PORT", "LOOM_CONTENT_WRITER_PORTS", "LOOM_CONTENT_WRITER_SECRET")
SERVER = (*LISTENER, "LOOM_CONTENT_BACKUP_DESTINATION")


def _index(words: str) -> list[int]:
    return [i for i, step in enumerate(STEPS) if words in step.get("run", "")]


def _env(step: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: step.get("env", {}).get(name) for name in names}


def _processes(step: dict[str, Any]) -> int:
    """The web processes a boot step starts."""
    workers = re.search(r"LOOM_WEB_WORKERS=(\d+)", step["run"])
    assert workers, step["name"]
    return int(workers.group(1))


def test_the_batch_log_replicates_after_the_migrations_and_the_shard_after_the_first_boot() -> None:
    [migrate] = _index("python -m server.cli migrate")
    [replicas] = _index("python dev/ci_content_tier.py")
    [shard] = _index("python -m server.cli content shard add")
    boots = _index("scripts/serve.sh")
    smoke = _index(SMOKE)
    assert migrate < replicas < boots[0] < shard < smoke[0]


def test_each_server_step_takes_the_same_tier_settings_and_the_job_env_takes_none() -> None:
    boots = [STEPS[i] for i in _index("scripts/serve.sh")]
    assert len(boots) == 2
    tier = [_env(step, SERVER) for step in boots]
    assert None not in tier[0].values()
    assert tier[1] == tier[0]
    # A writer port lengthens the wait an org deletion states, which test cases check.
    assert not [name for name in JOB["env"] if name.startswith("LOOM_CONTENT_")]


def test_each_smoke_step_counts_the_listeners_of_the_servers_booted_before_it() -> None:
    server = _env(STEPS[_index("scripts/serve.sh")[0]], LISTENER)
    smoke = _index(SMOKE)
    assert len(smoke) == 2
    for i in smoke:
        assert _env(STEPS[i], LISTENER) == server
        processes = sum(_processes(STEPS[b]) for b in _index("scripts/serve.sh") if b < i)
        listeners = int(STEPS[i]["env"]["LOOM_TEST_WRITER_LISTENERS"])
        assert listeners == processes <= int(server["LOOM_CONTENT_WRITER_PORTS"])


def test_the_clickhouse_of_ci_runs_the_keeper_the_replicas_need() -> None:
    # compose.yaml mounts the same files (test_ci_clickhouse_matches_dev_compose.py).
    config = (ROOT / "deploy/clickhouse-config/keeper.xml").read_text(encoding="utf-8")
    assert "<keeper_server>" in config and "<zookeeper>" in config
    script = (ROOT / "dev/ci_start_clickhouse.sh").read_text(encoding="utf-8")
    assert '-v "$CFG/keeper.xml:/etc/clickhouse-server/config.d/keeper.xml:ro"' in script


class _Client:
    """A ClickHouse client whose batch log has engine `engine_full`; records commands."""

    def __init__(self, engine_full: str) -> None:
        self.engine_full = engine_full
        self.commands: list[str] = []

    def query(self, sql: str, parameters: dict[str, str]) -> Any:
        assert parameters == {"db": "loom", "name": "content_batch_logs"}
        engine = self.engine_full.split(" ", 1)[0].split("(", 1)[0]
        return type("Result", (), {"result_rows": [(engine, self.engine_full)]})

    def command(self, sql: str) -> None:
        self.commands.append(sql)


@pytest.fixture
def schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ch_database", "loom")


def _verbs(commands: list[str]) -> list[str]:
    return [" ".join(c.split()[:2]) for c in commands]


@pytest.mark.usefixtures("schema")
def test_the_batch_log_is_swapped_only_once_its_second_replica_is_in_sync() -> None:
    client: Any = _Client("MergeTree ORDER BY (org_id, ns_id)")
    assert ci_content_tier.replicate_batch_log(client) is True
    assert _verbs(client.commands) == [
        "DROP DATABASE",
        "DROP TABLE",
        "CREATE TABLE",
        "INSERT INTO",
        "CREATE DATABASE",
        "CREATE TABLE",
        "SYSTEM SYNC",
        "EXCHANGE TABLES",
        "DROP TABLE",
    ]
    r1, r2 = (c for c in client.commands if c.startswith("CREATE TABLE"))
    assert "'r1')" in r1 and "'r2')" in r2
    assert r2.split(" AS ")[1].startswith("loom.content_batch_logs_replicated ")


@pytest.mark.usefixtures("schema")
def test_a_replicated_batch_log_is_left_as_it_is_but_for_the_table_a_stopped_swap_left() -> None:
    client: Any = _Client("ReplicatedMergeTree('/p', 'r1') ORDER BY (org_id, ns_id)")
    assert ci_content_tier.replicate_batch_log(client) is False
    assert client.commands == ["DROP TABLE IF EXISTS loom.content_batch_logs_replicated SYNC"]


BATCH_LOG = (
    "MergeTree PARTITION BY toDate(written_at) ORDER BY (org_id, ns_id) "
    "SETTINGS index_granularity = 8192"
)


@pytest.mark.parametrize(
    ("engine_full", "want"),
    [
        (
            BATCH_LOG,
            "ReplicatedMergeTree('/p', 'r1') PARTITION BY toDate(written_at) "
            "ORDER BY (org_id, ns_id) SETTINGS index_granularity = 8192",
        ),
        ("MergeTree() ORDER BY tuple()", "ReplicatedMergeTree('/p', 'r1') ORDER BY tuple()"),
        ("MergeTree", "ReplicatedMergeTree('/p', 'r1')"),
    ],
)
def test_a_merge_tree_engine_becomes_a_replica_with_the_same_clauses(
    engine_full: str, want: str
) -> None:
    assert ci_content_tier.replicated_engine(engine_full, "/p", "r1") == want


@pytest.mark.parametrize(
    "engine_full", ["ReplacingMergeTree(version) ORDER BY id", "MergeTreeX ORDER BY id", "Log"]
)
def test_an_engine_of_another_family_is_refused(engine_full: str) -> None:
    with pytest.raises(ValueError, match="not a MergeTree engine"):
        ci_content_tier.replicated_engine(engine_full, "/p", "r1")

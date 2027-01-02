"""The content tier of CI's integration-postgres job (`dev/ci_content_tier.py`,
docs/development/testing.md#the-content-tier): the steps that start it run in the order
its stores need, every server of the job takes the same listener settings, and the
smoke test's steps take the settings and listener count of the servers booted before
them."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from dev import ci_content_tier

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
    [replicas] = _index("python dev/ci_content_tier.py replicas")
    [shard] = _index("python dev/ci_content_tier.py shard")
    boots = _index("scripts/serve.sh")
    smoke = _index(SMOKE)
    assert migrate < replicas < boots[0] < shard < smoke[0]


def test_every_server_takes_the_same_listener_settings_and_the_pytest_processes_none() -> None:
    boots = [STEPS[i] for i in _index("scripts/serve.sh")]
    assert len(boots) == 2
    settings = [_env(step, SERVER) for step in boots]
    assert None not in settings[0].values()
    assert settings[1] == settings[0]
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


def test_the_clickhouse_of_ci_and_of_the_dev_stack_runs_the_keeper_the_replicas_need() -> None:
    keeper = "deploy/clickhouse-config/keeper.xml"
    config = (ROOT / keeper).read_text(encoding="utf-8")
    assert "<keeper_server>" in config and "<zookeeper>" in config
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert f"./{keeper}:/etc/clickhouse-server/config.d/keeper.xml:ro" in compose
    script = (ROOT / "dev/ci_start_clickhouse.sh").read_text(encoding="utf-8")
    assert '-v "$CFG/keeper.xml:/etc/clickhouse-server/config.d/keeper.xml:ro"' in script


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

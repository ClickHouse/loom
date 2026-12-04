"""The mixed-version gate skips cleanly where it cannot run."""

from __future__ import annotations

import pytest

from scripts.gates import mixed_version


@pytest.mark.parametrize("previous_repair", [False, True])
@pytest.mark.parametrize("lossy", [False, True])
@pytest.mark.parametrize("require_lossy", [False, True])
def test_shared_repair_checks_the_selected_builds_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    lossy: bool,
    require_lossy: bool,
    previous_repair: bool,
) -> None:
    import json
    from types import SimpleNamespace

    from server.core.hashing import sha256_value
    from server.memory.domain.excerpt import build_excerpt

    value = {"keep": 1, "clear": None, "nested": {"ok": 2, "empty": {}, "clear": None}}
    projection = {"keep": 1, "nested": {"ok": 2}}
    saved = {}
    repaired = set()

    def call(writer, token, op, body):
        ns = body["namespace"]
        copy = projection if writer == "N-1" and lossy else value
        if op == "memory.verify":
            return {"content_sha256": sha256_value(value)}
        if op == "memory.get":
            return {"value": copy}
        if op == "memory.promote":
            saved[ns] = {"value": json.dumps(copy)}
        return {}

    def sql(port, query, params):
        ns = params["ns"]
        if "FROM loom.shared" in query:
            return json.dumps(saved[ns])
        if "FROM loom.memory FINAL" in query:
            return json.dumps({"value": json.dumps(value), "native": json.dumps(projection)})
        copy = json.loads(saved[ns]["value"])
        done = ns in repaired
        return json.dumps(
            {
                "embedding_model": "new" if done else "old",
                "embedding_dim": 2 if done else 0,
                "embedding": [0.1, 0.2] if done else [],
                "content_excerpt": build_excerpt(saved[ns]["value"], memory_key=params["source"]),
                "content_sha256": sha256_value(copy)
                if previous_repair or ns.endswith("full")
                else "",
                "version": 11 if done else 10,
                "verified": int(copy == value),
                "tombstoned_at": None,
            }
        )

    def run(cmd, **kwargs):
        ns = cmd[-1]
        repaired.add(ns)
        source = f"shared-repair/{ns.removeprefix('shared-repair-')}/source"
        excerpt = build_excerpt(saved[ns]["value"], memory_key=source)
        return SimpleNamespace(
            stdout=json.dumps(
                {
                    "first": [
                        {"namespace": ns, "memory_key": source.replace("/source", "/target")}
                    ],
                    "first_failed": [],
                    "first_poisoned": [],
                    "reconciled": [],
                    "texts": [excerpt],
                    "vectors": [[0.1, 0.2]],
                    "model": "new",
                    "dim": 2,
                    "all_texts": [excerpt],
                    "second": 0,
                    "second_failed": [],
                    "second_poisoned": [],
                    "unchanged": True,
                }
            )
        )

    def server(writer):
        return SimpleNamespace(
            workers="off",
            tree=tmp_path,
            env=lambda: {},
            call=lambda *args: call(writer, *args),
        )

    monkeypatch.setattr(mixed_version, "mint", lambda *args: "token")
    monkeypatch.setattr(mixed_version, "sql", sql)
    monkeypatch.setattr(mixed_version.subprocess, "run", run)
    scenario = mixed_version.Scenario(server("N-1"), server("N"), server("N"), 1)
    scenario.require_lossy_copy = require_lossy
    scenario.repair_previous_promotions = previous_repair
    scenario.shared_embedding_repair()
    assert repaired == (
        {"shared-repair-legacy", "shared-repair-full"}
        if previous_repair
        else {"shared-repair-full"}
    )
    if require_lossy and not lossy and previous_repair:
        assert scenario.failures == ["the pinned build saves the lossy native projection"]
    else:
        assert scenario.failures == []


def test_ci_requires_previous_published_and_pinned_builds() -> None:
    import yaml

    job = yaml.safe_load((mixed_version.ROOT / ".github/workflows/ci.yml").read_text())["jobs"][
        "mixed-version"
    ]
    assert {row["base"] for row in job["strategy"]["matrix"]["include"]} == {
        "HEAD~1",
        "47b479dcdae4c089aef2690428fa4c9a8f54554c",
        mixed_version.LOSSY_PROMOTION_BASE,
    }
    assert any(
        step.get("run")
        == 'python scripts/gates/mixed_version.py --require --base "${{ matrix.base }}"'
        for step in job["steps"]
    )


def test_without_docker_the_gate_skips_with_exit_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.main([]) == 0
    assert "skipped" in capsys.readouterr().out


def test_with_require_the_gate_fails_where_it_cannot_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.main(["--require"]) == 1
    assert "cannot run" in capsys.readouterr().out


def test_without_npm_no_bundle_is_built(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text("{}")
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.build_frontend(tmp_path) is False


def test_the_next_tree_carries_one_migration_more(tmp_path) -> None:
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "029_instances.sql").write_text("SELECT 1;\n")
    (migrations / "030_shared_replica_state.sql").write_text("SELECT 1;\n")
    assert mixed_version.add_noop_migration(tmp_path) == "031_mixed_version_gate.sql"
    assert (migrations / "031_mixed_version_gate.sql").read_text().endswith("SELECT 1;\n")


@pytest.mark.parametrize("conflict", [False, True])
def test_an_isolated_container_name_is_removed_only_after_a_successful_start(
    monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    import subprocess
    from types import SimpleNamespace

    calls = []
    monkeypatch.setenv("LOOM_CH_CONTAINER", "test-mixed-isolated")
    monkeypatch.setattr(mixed_version, "_free_port", lambda: 18123)
    monkeypatch.setattr(
        mixed_version.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200)
    )

    def run(cmd, **kwargs):
        calls.append(cmd)
        if conflict and cmd[:2] == ["docker", "run"]:
            raise subprocess.CalledProcessError(125, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(mixed_version.subprocess, "run", run)
    if conflict:
        with pytest.raises(subprocess.CalledProcessError):
            with mixed_version.clickhouse(False):
                pytest.fail("a failed container start must not yield a store")
        assert len(calls) == 1
    else:
        with mixed_version.clickhouse(False) as port:
            assert port == 18123
        assert calls[-1] == ["docker", "rm", "-f", "-v", "test-mixed-isolated"]
    assert calls[0][calls[0].index("--name") + 1] == "test-mixed-isolated"

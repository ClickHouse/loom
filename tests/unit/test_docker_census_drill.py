"""The host-census retirement drill: its order, and the guest it is confined to."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import scripts.gates.docker_census_drill as drill

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose"]
CONTAINER = "a" * 64


def _fake(monkeypatch: pytest.MonkeyPatch, *, paused_refusal: str) -> list[object]:
    events: list[object] = []
    reads = iter(
        [
            [{"participant_id": "w1", "expired": False}],
            [{"participant_id": "w1", "expired": True}],
            [{"participant_id": "w1", "expired": True}, {"participant_id": "w2", "expired": True}],
            [],
        ]
    )

    def outside(_compose: list[str], *args: str) -> list[dict[str, object]]:
        events.append(args[0])
        if args[0] == "orphans":
            assert args[1] == CONTAINER
        return next(reads)

    def subprocess_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        assert tuple(argv[-len(drill.RETIRE_FROM_HOST) - 1 : -1]) == drill.RETIRE_FROM_HOST
        paused = ("pause", "loom") in events and ("unpause", "loom") not in events
        events.append(("retire", argv[-1], "paused" if paused else "gone"))
        if paused:
            return SimpleNamespace(returncode=1, stdout="", stderr=paused_refusal)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(drill, "outside", outside)
    monkeypatch.setattr(subprocess, "run", subprocess_run)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(drill, "run", lambda *args: events.append(tuple(args[len(COMPOSE) :])))
    return events


def test_a_paused_run_blocks_and_a_replaced_one_is_retired_from_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _fake(monkeypatch, paused_refusal=drill.REFUSAL)
    captured = drill.paused_run_refuses(COMPOSE, CONTAINER)
    drill.replaced_run_retires(COMPOSE, CONTAINER, captured)
    assert events == [
        "orphans",
        ("pause", "loom"),
        "orphans",
        ("retire", "w1", "paused"),
        ("unpause", "loom"),
        ("kill", "loom"),
        ("up", "-d", "--force-recreate", "--wait", "--wait-timeout", "300", "loom"),
        "orphans",
        ("retire", "w1", "gone"),
        ("retire", "w2", "gone"),
        "census-retired",
    ]


def test_a_paused_run_that_retires_for_another_reason_fails_and_unpauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _fake(monkeypatch, paused_refusal="boom")
    with pytest.raises(AssertionError, match="paused container"):
        drill.paused_run_refuses(COMPOSE, CONTAINER)
    assert events[-1] == ("unpause", "loom")


def test_the_retirement_is_the_documented_command() -> None:
    replicas = (ROOT / "docs/operations/replicas.md").read_text()
    assert " ".join(drill.RETIRE_FROM_HOST) + " <participant_id>" in re.sub(
        r"\s*\\\n\s*", " ", replicas
    )


def test_the_drill_refuses_outside_its_guest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_CENSUS_DRILL_GUEST", raising=False)
    monkeypatch.setattr(drill, "run", lambda *_a, **_k: pytest.fail("ran outside the guest"))
    with pytest.raises(SystemExit, match="virtual machine"):
        drill.drill("loom:census-drill", "clickhouse/clickhouse-server:26.9")


def test_the_fork_smoke_never_runs_the_privileged_retirement() -> None:
    smoke = (ROOT / "scripts/gates/docker_provider_smoke.py").read_text()
    quickstart = (ROOT / "scripts/gates/docker_quickstart_smoke.py").read_text()
    for source in (smoke, quickstart):
        assert "--pid=host" not in source and "docker_census_drill" not in source


def test_the_guest_job_holds_no_credential_and_shares_nothing_with_the_runner() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker-smoke.yml").read_text())
    job = workflow["jobs"]["census-drill"]
    assert workflow["permissions"] == {"contents": "read"} and "permissions" not in job
    (checkout,) = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["persist-credentials"] is False
    text = yaml.safe_dump(job)
    assert "secrets." not in text and "github.token" not in text
    (step,) = [s for s in job["steps"] if "docker_census_drill_vm.sh" in s.get("run", "")]
    assert set(step["env"]) == {"CLICKHOUSE_IMAGE"}
    vm = (ROOT / "scripts/gates/docker_census_drill_vm.sh").read_text()
    # No shared folder, no Docker socket, no runner environment into the guest: the
    # data disk holds the archive, the image and the drill's command, read-only.
    for shared in ("-virtfs", "-fsdev", "/docker.sock", "vhost-user", "GITHUB_", "ACTIONS_"):
        assert shared not in vm, shared
    assert "readonly=on" in vm and "LABEL=drill" in vm
    assert "LOOM_CENSUS_DRILL_GUEST=1 python3 scripts/gates/docker_census_drill.py" in vm


def test_the_guest_waits_for_dockerd_before_loading_the_image() -> None:
    vm = (ROOT / "scripts/gates/docker_census_drill_vm.sh").read_text()
    drill_sh = vm[vm.index('cat > "$work/data/drill.sh"') : vm.index("size=$((")]
    assert drill_sh.index("until docker info") < drill_sh.index("docker load")


def test_the_guest_log_is_printed_with_workflow_commands_off() -> None:
    lines = (ROOT / "scripts/gates/docker_census_drill_vm.sh").read_text().splitlines()
    printed = lines.index('tail -n 200 "$work/serial.log"')
    assert lines[printed - 1] == 'echo "::stop-commands::$token"'
    assert lines[printed + 1] == 'echo "::$token::"'
    assert any(line.startswith("token=$(od ") and "/dev/urandom" in line for line in lines)

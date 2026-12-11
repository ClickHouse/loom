"""Exercise real dashboard provider actions and storage recovery in Docker.

Validation uses deterministic HTTP fixtures, not paid-provider credentials.
"""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path

from scripts.gates.docker_quickstart_smoke import request, run

ROOT = Path(__file__).resolve().parents[2]


def wait_status(base: str, predicate: Callable[[dict], bool], *, timeout: float = 240) -> dict:
    deadline = time.monotonic() + timeout
    latest = {}
    while time.monotonic() < deadline:
        latest = request(base, "/v1/admin/models")
        if predicate(latest):
            return latest
        pending = latest.get("pending")
        if pending and pending["state"] == "failed":
            raise AssertionError(f"Provider rebuild failed: {pending}")
        time.sleep(1)
    raise AssertionError(f"Timed out waiting for provider activation: {latest}")


def configure(base: str, model: str, dimensions: int, key: str | None = None) -> dict:
    status = request(base, "/v1/admin/models")
    payload = {
        "expected_version": status["version"],
        "llm": {"provider": "openai", "model": "gpt-6-luna", "verification_models": []},
        "embedding": {
            "provider": "compatible",
            "model": model,
            "dimensions": dimensions,
            "base_url": "http://provider-smoke:8080/v1",
        },
        # The LLM transport alone is redirected in the test's Compose override.
        # Server-side validation, authorization and encrypted persistence are real.
        "keys": {"compatible": key, "openai": "docker-smoke-llm-key"} if key is not None else {},
    }
    return request(base, "/v1/admin/models", payload)


def control(compose: list[str], failed_model: str) -> None:
    script = (
        "import urllib.request; "
        "urllib.request.urlopen(urllib.request.Request('http://localhost:8080/control', "
        f"data={json.dumps({'failed_model': failed_model}).encode()!r}, "
        "headers={'Content-Type':'application/json'})).read()"
    )
    run(*compose, "exec", "-T", "provider-smoke", "python", "-c", script)


def data_check(compose: list[str], *args: str) -> list[dict] | None:
    source = (ROOT / "scripts/gates/docker_provider_data.py").read_text()
    if args[0] == "diagnostic":
        subprocess.run(
            [*compose, "exec", "-T", "loom", "python", "-", *args],
            input=source,
            text=True,
            check=True,
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
        return None
    if args[0] == "workers":
        result = subprocess.run(
            [*compose, "exec", "-T", "loom", "python", "-", *args],
            input=source,
            text=True,
            check=True,
            capture_output=True,
        )
        return json.loads(result.stdout)
    run(*compose, "exec", "-T", "loom", "python", "-", *args, input=source, text=True)
    return None


# `loom participant retire` run as root in the host's initial PID namespace: the
# census of every host process proves a removed container's run exited
# (docs/architecture/provider-reconfiguration.md, where a stopped participant can be
# retired). Docker's default AppArmor profile denies reading the namespace links of
# processes outside it.
RETIRE_FROM_HOST = (
    "--pid=host",
    "--user",
    "0",
    "--cap-add",
    "SYS_PTRACE",
    "--security-opt",
    "apparmor=unconfined",
    "--entrypoint",
    "loom",
    "loom",
    "participant",
    "retire",
    "--participant",
)


def outside(compose: list[str], *args: str) -> list[dict]:
    """A data check from a one-off container of the image: `loom` may be paused or gone."""
    source = (ROOT / "scripts/gates/docker_provider_data.py").read_text()
    result = subprocess.run(
        [*compose, "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "loom", "-", *args],
        input=source,
        text=True,
        check=True,
        capture_output=True,
        timeout=120,
    )
    lines = result.stdout.strip().splitlines()
    return json.loads(lines[-1]) if lines else []


def retire_from_host(compose: list[str], participant: str) -> tuple[int, str]:
    result = subprocess.run(
        [*compose, "run", "--rm", "--no-deps", "-T", *RETIRE_FROM_HOST, participant],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    print(result.stdout + result.stderr, end="")
    return result.returncode, result.stderr


def recover_replaced_container(compose: list[str]) -> None:
    """Issue #2007: `docker kill` and a forced recreation leave the old container's
    participants unretired. A paused run with expired heartbeats still refuses; once
    the run is gone, the host's census retires them and a reconfiguration completes."""
    found = subprocess.run(
        [*compose, "ps", "-q", "--no-trunc", "loom"], capture_output=True, text=True, check=True
    )
    (container,) = found.stdout.split()
    captured = outside(compose, "orphans", container)
    assert captured, "The running container has no participant"
    run(*compose, "pause", "loom")
    try:
        deadline = time.monotonic() + 180
        while not all(row["expired"] for row in captured):
            assert time.monotonic() < deadline, f"Heartbeats did not expire: {captured}"
            time.sleep(5)
            captured = outside(compose, "orphans", container)
        for row in captured:
            code, refusal = retire_from_host(compose, row["participant_id"])
            assert code == 1 and "no verifiable exact physical-death proof" in refusal, (
                "A paused container's run must block its retirement"
            )
    finally:
        run(*compose, "unpause", "loom")
    run(*compose, "kill", "loom")
    run(*compose, "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "180", "loom")
    left = outside(compose, "orphans", container)
    assert {row["participant_id"] for row in left} >= {row["participant_id"] for row in captured}
    for row in left:
        assert retire_from_host(compose, row["participant_id"])[0] == 0, (
            "The host's census must retire a killed and replaced container's participant"
        )
    outside(compose, "census-retired", json.dumps([row["participant_id"] for row in left]))


def dashboard_action(base: str, action: str, *args: str) -> dict:
    script = ROOT / "frontend/scripts/docker-provider-ui.mjs"
    result = subprocess.run(
        ["node", str(script), base, action, *args],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if result.returncode:
        # Only fixture credentials are used here. Keep the browser's locator
        # diagnostic visible instead of replacing it with a bare exit code.
        raise RuntimeError(f"Dashboard smoke action failed:\n{result.stderr[-4000:]}")
    return json.loads(result.stdout.strip())


def wait_admission(base: str) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            saved = request(
                base,
                "/v1/memory.get",
                {
                    "org": "dev",
                    "namespace": "local",
                    "agent": "docker-smoke",
                    "memory_key": "docker/smoke",
                },
            )
            assert saved["found"] and saved["value"] == "Docker memory persists", saved
            return
        except urllib.error.HTTPError as error:
            if error.code != 503:
                raise
        time.sleep(1)
    raise AssertionError("Provider committed but data-plane admission did not resume")


def smoke_providers(base: str, compose: list[str]) -> None:
    override = Path(compose[-1])
    configuration = json.loads(override.read_text())
    # Match serve.sh's finite request grace so the lifespan fits Compose's stop grace.
    configuration["services"]["loom"]["entrypoint"] = [
        "python",
        "-m",
        "uvicorn",
        "docker_provider_app:app",
        "--host",
        "0.0.0.0",
        "--port",
        "7777",
        "--workers",
        "2",
        "--timeout-graceful-shutdown",
        "10",
    ]
    configuration["services"]["loom"]["volumes"] = [
        f"{ROOT / 'tests/fixtures/docker_provider_app.py'}:/app/docker_provider_app.py:ro"
    ]
    override.write_text(json.dumps(configuration))
    # The installer/default entrypoint has already passed the baseline smoke.
    # Only the provider phase substitutes deterministic upstream HTTP responses.
    run(*compose, "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "180", "loom")
    environment = request(base, "/v1/admin/models")
    assert environment["source"] == "environment", environment
    data_check(compose, "seed")
    saved = dashboard_action(base, "apply", "docker-smoke-8", "8", "docker-smoke-embedding-key")
    assert saved["state"] == "queued", saved
    status = wait_status(base, lambda row: row["pending"] is None and row["source"] == "dashboard")
    assert status["embedding_model"] == "docker-smoke-8" and status["configured_keys"]["compatible"]
    wait_admission(base)
    data_check(compose, "docker-smoke-8", "8")

    # A key-only change needs neither rebuild nor container recreation.
    rotation = dashboard_action(base, "apply", "docker-smoke-8", "8", "docker-smoke-rotated-key")
    assert rotation["state"] == "active", rotation
    # The install is coded: a width the codec cannot take is refused before any rebuild.
    try:
        configure(base, "docker-smoke-12", 12)
    except urllib.error.HTTPError as error:
        body = error.read().decode()
        assert error.code == 422 and "unsupported_dimensions" in body, (error.code, body)
    else:
        raise AssertionError("A coded install must refuse a 12-dimension model")
    control(compose, "docker-smoke-16")
    saved = dashboard_action(base, "apply", "docker-smoke-16", "16")
    assert saved["state"] == "queued", saved
    failed = wait_status(
        base, lambda row: bool(row["pending"] and row["pending"]["state"] == "failed")
    )
    assert failed["embedding_model"] == "docker-smoke-8", failed
    assert failed["pending"]["error_code"] == "rebuild_rebuild_failed", failed
    try:
        request(
            base,
            "/v1/memory.get",
            {
                "org": "dev",
                "namespace": "local",
                "agent": "docker-smoke",
                "memory_key": "docker/smoke",
            },
        )
    except urllib.error.HTTPError as error:
        assert error.code == 503, error.code
    else:
        raise AssertionError("Failed rebuild must keep data-plane maintenance closed")

    control(compose, "")
    dashboard_action(base, "retry")
    # Keep the supervisor's PID namespace: a different namespace cannot certify
    # death. A live worker retires the exact crashed worker after its queries end.
    data_check(compose, "crash-worker")
    status = wait_status(base, lambda row: row["pending"] is None)
    assert status["embedding_model"] == "docker-smoke-16" and status["embedding_dimensions"] == 16
    wait_admission(base)
    data_check(compose, "docker-smoke-16", "16")
    workers = data_check(compose, "workers")
    assert workers is not None and len(workers) == 2
    run(*compose, "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "180", "loom")
    # Recreation is graceful; prove the captured workers actually retired instead
    # of treating Docker's container replacement as process-death evidence.
    data_check(compose, "retired", json.dumps(workers))
    status = request(base, "/v1/admin/models")
    assert status["source"] == "dashboard" and status["embedding_model"] == "docker-smoke-16"
    wait_admission(base)
    data_check(compose, "docker-smoke-16", "16")
    # A killed and replaced container's participants are retired from the host; the
    # environment reset below is the provider reconfiguration that would wait on them.
    recover_replaced_container(compose)
    wait_admission(base)
    reset = dashboard_action(base, "reset")
    assert reset["state"] == "queued", reset
    try:
        status = wait_status(
            base, lambda row: row["pending"] is None and row["source"] == "environment"
        )
    except BaseException:
        try:
            data_check(compose, "diagnostic", reset["config_id"])
        except BaseException:  # noqa: BLE001 — diagnostic failure must preserve activation failure
            print("Provider reset diagnostic unavailable")
        raise
    assert status["embedding_model"] == environment["embedding_model"], status
    assert status["llm_model"] == environment["llm_model"], status
    wait_admission(base)
    data_check(compose, environment["embedding_model"], str(environment["embedding_dimensions"]))
    print(
        "PASS provider Docker flow: configuration, key rotation, failed rebuild, "
        "retry, two-worker coordination, crash/recreate persistence, killed-container "
        "retirement from the host, environment reset"
    )

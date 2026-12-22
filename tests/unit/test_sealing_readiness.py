"""The sealing root's configuration and key manager: readiness refuses a configuration that
cannot seal, and a server with auth on and no sealing root, never a key manager that does not
answer; an unwrap that fails or hangs leaves the root unavailable, raises Health's
`sealing_root`, and is tried again only after a backoff."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import sealing
from server.core import secrets_at_rest
from server.core.secrets_at_rest import sealing_state
from server.observability.problems import HealthState, _sealing_problems
from server.settings import settings

SIGNING = "j" * 40
ROOT = "r" * 40


@pytest.fixture(autouse=True)
def roots(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("sealing_secret", "sealing_secret_previous", "sealing_kms_key"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "sealing_kms_command", "")
    monkeypatch.setattr(settings, "jwt_secret", SIGNING)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    secrets_at_rest._reset_for_tests()
    sealing._reset_for_tests()
    yield
    secrets_at_rest._reset_for_tests()
    sealing._reset_for_tests()


def _command(script: str) -> str:
    return json.dumps([sys.executable, "-c", script])


def _key_manager(monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped-root")
    monkeypatch.setattr(settings, "sealing_kms_command", _command(script))


@pytest.mark.parametrize(
    ("env", "refusal"),
    [
        ({}, sealing.NO_ROOT),
        # Opening values under the previous root alone still seals nothing.
        ({"sealing_secret_previous": ROOT}, sealing.NO_ROOT),
        (
            {"sealing_secret": ROOT, "sealing_kms_key": "wrapped"},
            "set LOOM_SEALING_SECRET or LOOM_SEALING_KMS_KEY, not both",
        ),
        ({"sealing_kms_key": "wrapped"}, "LOOM_SEALING_KMS_KEY needs LOOM_SEALING_KMS_COMMAND"),
        ({"sealing_secret": "r" * 31}, "LOOM_SEALING_SECRET is shorter than 32 bytes"),
        (
            {"sealing_secret": SIGNING},
            "LOOM_SEALING_SECRET equals LOOM_JWT_SECRET: the sealing root must differ from "
            "the signing root",
        ),
        (
            {"sealing_secret": ROOT, "sealing_secret_previous": SIGNING},
            "LOOM_SEALING_SECRET_PREVIOUS equals LOOM_JWT_SECRET: the sealing root must differ "
            "from the signing root",
        ),
    ],
)
def test_readiness_refuses_a_configuration_that_cannot_seal(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], refusal: str
) -> None:
    for name, value in env.items():
        monkeypatch.setattr(settings, name, value)
    result = sealing.readiness_check()
    assert (result.ok, result.reason) == (False, refusal)


@pytest.mark.parametrize(
    "env",
    [
        {"sealing_secret": ROOT},
        {"sealing_secret": ROOT, "sealing_secret_previous": "p" * 40},
        {"sealing_kms_key": "wrapped", "sealing_kms_command": '["false"]'},
        # With auth off a token grants nothing a tokenless call lacks: no root, or one equal
        # to the signing root, is no refusal.
        {"auth_required": False},
        {"auth_required": False, "sealing_secret": SIGNING},
    ],
)
def test_readiness_passes_a_configuration_that_can_seal(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for name, value in env.items():
        monkeypatch.setattr(settings, name, value)
    assert sealing.readiness_check().ok


def test_a_key_manager_root_is_read_from_its_stdout_with_the_wrapped_root_on_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _key_manager(monkeypatch, "import sys; print(sys.stdin.read().upper() + 'X' * 30)")
    asyncio.run(sealing.unwrap_once())
    assert secrets_at_rest.sealing_root() == "WRAPPED-ROOT" + "X" * 30
    assert sealing_state() == "ready"
    assert sealing.readiness_check().ok


@pytest.mark.parametrize(
    "script",
    [
        "import sys; sys.exit(1)",
        "print('short')",
        "import sys; print('r' * 40); sys.exit(2)",
    ],
)
def test_a_key_manager_that_fails_leaves_readiness_green_and_raises_the_problem(
    monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    _key_manager(monkeypatch, script)
    asyncio.run(sealing.unwrap_once())
    assert secrets_at_rest.sealing_root() == ""
    assert sealing_state() == "unavailable"
    assert sealing.readiness_check().ok
    state = HealthState(sealing_state=sealing_state())
    (problem,) = _sealing_problems(state)
    assert (problem.code, problem.severity) == ("sealing_root", "error")
    assert "LOOM_SEALING_KMS_COMMAND" in problem.fix


def test_a_key_manager_root_equal_to_the_signing_root_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _key_manager(monkeypatch, f"print({SIGNING!r})")
    asyncio.run(sealing.unwrap_once())
    assert secrets_at_rest.sealing_root() == ""
    result = sealing.readiness_check()
    assert (result.ok, result.reason) == (
        False,
        "the root LOOM_SEALING_KMS_KEY unwraps equals LOOM_JWT_SECRET: the sealing root must "
        "differ from the signing root",
    )
    # A process whose startup gate passed before this unwrap stays ready: Health names it.
    state = HealthState(sealing_state="unavailable", sealing_refusal=result.reason)
    (problem,) = _sealing_problems(state)
    assert (problem.code, problem.severity) == ("sealing_root", "error")
    assert result.reason in problem.message


def test_a_hung_key_manager_is_stopped_and_the_next_unwrap_waits_its_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many refreshes (one per source turn, one per keyring interval) call a failing key
    manager once per backoff step, not once each."""
    _key_manager(monkeypatch, "import time; time.sleep(30)")
    monkeypatch.setattr(sealing, "_UNWRAP_TIMEOUT_S", 0.2)
    clock = [1000.0]
    # The module's clock only: the event loop keeps its own, which the timeout runs on.
    monkeypatch.setattr(sealing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    started = time.monotonic()
    asyncio.run(sealing.unwrap_once())
    assert time.monotonic() - started < 10
    assert sealing_state() == "unavailable"
    calls: list[int] = []
    real = sealing._unwrapped

    async def counted() -> str:
        calls.append(1)
        return await real()

    monkeypatch.setattr(sealing, "_unwrapped", counted)
    _key_manager(monkeypatch, f"print({ROOT!r})")
    for _ in range(50):
        asyncio.run(sealing.refresh())
    assert calls == []
    clock[0] += sealing._BACKOFF_S[0]
    asyncio.run(sealing.refresh())
    assert calls == [1]
    assert sealing_state() == "ready"


@pytest.mark.parametrize("backoff", [True, False], ids=["counted", "uncounted"])
def test_a_try_ahead_of_the_boots_leaves_the_boots_own_try_to_run(
    monkeypatch: pytest.MonkeyPatch, backoff: bool
) -> None:
    """The boot's embedder check before enrolling asks the key manager first, uncounted: a
    key manager that answers by the boot's own refresh is unwrapped there, not one backoff
    step and one refresh interval later. A counted failure makes that refresh wait."""
    clock = [1000.0]
    monkeypatch.setattr(sealing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    _key_manager(monkeypatch, "import sys; sys.exit(1)")
    asyncio.run(sealing.unwrap_once(backoff=backoff))
    assert sealing_state() == "unavailable"
    _key_manager(monkeypatch, f"print({ROOT!r})")
    asyncio.run(sealing.refresh())
    assert sealing_state() == ("unavailable" if backoff else "ready")


def test_a_try_ahead_of_the_boots_counts_a_key_manager_that_did_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key manager that did not answer within the bound is counted on the try ahead of the
    boot's own too, so the boot's refresh waits its backoff step instead of holding the boot
    a second bound. Fails when the uncounted try leaves that refresh to run it again."""
    _key_manager(monkeypatch, "import time; time.sleep(30)")
    monkeypatch.setattr(sealing, "_UNWRAP_TIMEOUT_S", 0.2)
    clock = [1000.0]
    monkeypatch.setattr(sealing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    asyncio.run(sealing.unwrap_once(backoff=False))
    assert sealing_state() == "unavailable"
    calls: list[int] = []

    async def answered() -> str:
        calls.append(1)
        return ROOT

    monkeypatch.setattr(sealing, "_unwrapped", answered)
    asyncio.run(sealing.refresh())
    assert calls == []
    clock[0] += sealing._BACKOFF_S[0]
    asyncio.run(sealing.refresh())
    assert (calls, sealing_state()) == ([1], "ready")


def test_a_cancelled_unwrap_stops_the_key_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a shutdown, or a caller's timeout, leaves the command running with the
    wrapped root on its stdin."""
    _key_manager(monkeypatch, "import time; time.sleep(30)")
    spawned: list[asyncio.subprocess.Process] = []
    real = asyncio.create_subprocess_exec

    async def cancelled() -> None:
        started = asyncio.Event()

        async def recorded(*argv: Any, **kw: Any) -> asyncio.subprocess.Process:
            spawned.append(await real(*argv, **kw))
            started.set()
            return spawned[-1]

        monkeypatch.setattr(asyncio, "create_subprocess_exec", recorded)
        unwrap = asyncio.ensure_future(sealing._unwrapped())
        async with asyncio.timeout(10):
            await started.wait()
        unwrap.cancel()
        with pytest.raises(asyncio.CancelledError):
            await unwrap

    asyncio.run(cancelled())
    assert spawned[0].returncode == -signal.SIGKILL  # stopped and reaped


def test_the_backoff_lengthens_with_each_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _key_manager(monkeypatch, "import sys; sys.exit(1)")
    clock = [0.0]
    monkeypatch.setattr(sealing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    waits = []
    for _ in range(len(sealing._BACKOFF_S) + 1):
        asyncio.run(sealing.unwrap_once())
        waits.append(sealing._retry_at - clock[0])
        clock[0] = sealing._retry_at
    assert waits == [*sealing._BACKOFF_S, sealing._BACKOFF_S[-1]]


def test_the_key_manager_runs_without_loom_settings_in_its_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapped root goes on stdin only; the signing roots, the stores' passwords and the
    model providers' keys stay out of the command's environment, and what its client needs
    (PATH) is kept."""
    monkeypatch.setenv("LOOM_JWT_SECRET", SIGNING)
    monkeypatch.setenv("LOOM_SEALING_KMS_KEY", "wrapped-root")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-example")
    script = (
        "import os; leaked = [k for k in os.environ if k.startswith(('LOOM_', 'OPENAI_'))]; "
        "print(('r' if 'PATH' in os.environ and not leaked else 'x') * 40)"
    )
    _key_manager(monkeypatch, script)
    asyncio.run(sealing.unwrap_once())
    assert secrets_at_rest.sealing_root() == "r" * 40


def test_an_unwrap_after_a_failure_reads_the_snapshots_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A snapshot loaded while the key manager had not answered holds the values under the
    root unopened: it is read again once the key manager answers, and not after an unwrap
    that succeeded at once."""
    reopened: list[int] = []

    async def reopen() -> None:
        reopened.append(1)

    clock = [1000.0]
    monkeypatch.setattr(sealing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    sealing.on_unwrap(reopen)
    sealing.on_unwrap(reopen)  # registered once
    _key_manager(monkeypatch, f"print({ROOT!r})")
    asyncio.run(sealing.refresh())
    assert sealing_state() == "ready" and reopened == []

    secrets_at_rest._reset_for_tests()
    _key_manager(monkeypatch, "import sys; sys.exit(1)")
    asyncio.run(sealing.refresh())
    assert sealing_state() == "unavailable" and reopened == []
    _key_manager(monkeypatch, f"print({ROOT!r})")
    clock[0] += sealing._BACKOFF_S[0]
    asyncio.run(sealing.refresh())
    assert sealing_state() == "ready" and reopened == [1]
    asyncio.run(sealing.refresh())
    assert reopened == [1]


def test_a_process_that_starts_while_the_key_manager_is_down_serves_and_opens_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key manager exits 1 at start. The boot does not stop: the saved model
    configuration under the root holds model work, the tracker sources and the repositories
    load with the values under the root unopened, and readiness stays green. Once the key
    manager answers, the refresh reads each snapshot again, and the values open."""
    import server.code.store.index as code_store
    from server import boot
    from server.auth import keyring
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import registry_repos
    from server.core.model_work_gate import ModelWorkGate
    from server.insights.app import provider_credentials, provider_runtime
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources as tracker_sources

    # Sealed under the root by a replica that holds it.
    monkeypatch.setattr(settings, "sealing_secret", ROOT)
    asyncio.run(sealing.refresh())
    envelope = secrets_at_rest.seal(provider_credentials._PURPOSE, "{}")
    password = registry_sources.encrypt_password("tracker-password")
    token = repo_registry.encrypt_token("repo-token")
    monkeypatch.setattr(settings, "sealing_secret", "")
    secrets_at_rest._reset_for_tests()

    config = {"config_id": "sealed", "state": "active", "version": 3, "envelope": envelope}
    gate = ModelWorkGate()
    monkeypatch.setattr(provider_runtime, "configurations", AsyncMock(return_value=[config]))
    monkeypatch.setattr(provider_runtime, "get_model_work_gate", lambda: gate)
    monkeypatch.setattr(provider_runtime, "_maintenance_config_id", None)
    monkeypatch.setattr(provider_runtime, "_sealed_held", "")
    monkeypatch.setattr(provider_runtime, "_applied_version", "")
    monkeypatch.setattr(provider_runtime, "_environment_settings", None)
    source = {
        "org": "acme",
        "name": "qa",
        "host": "ch.example.com",
        "port": 8443,
        "secure": True,
        "database": "tracker",
        "user": "reader",
        "password_enc": password,
        "namespaces_json": "{}",
    }
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources, "_read_rows", AsyncMock(return_value=[source]))
    repo = {"org": "acme", "namespace": "code", "repo": "acme/app", "github_token_enc": token}

    class Repos:
        def __init__(self, ch: Any = None) -> None:
            pass

        async def registry_rows(self) -> list[dict[str, Any]]:
            return [dict(repo, active=True)]

    monkeypatch.setattr(code_store, "CodeRepo", Repos)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(keyring, "loaded", lambda: True)  # a process that verifies tokens
    monkeypatch.setattr(keyring, "refresh", AsyncMock(return_value=True))
    clock = [1000.0]
    monkeypatch.setattr(sealing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    _key_manager(monkeypatch, "import sys; sys.exit(1)")
    repo_registry.reset_for_tests()
    registry_sources.reset_for_tests()

    def opened() -> tuple[str, str]:
        (src,) = tracker_sources.registered()
        (cfg,) = registry_repos()
        return src.password, cfg.github_token

    async def boot_then_answer() -> list[tuple[str, str]]:
        (loop,) = await boot.open_sealed_values()
        try:
            await registry_sources.refresh_db_sources(force=True)
            await repo_registry.read_registry()
            seen = [opened()]
            assert gate.closed and sealing_state() == "unavailable"
            assert sealing.readiness_check().ok and registry_sources.readiness_check().ok
            _key_manager(monkeypatch, f"print({ROOT!r})")
            clock[0] += sealing._BACKOFF_S[0]
            await sealing.refresh()
            return [*seen, opened()]
        finally:
            loop.cancel()

    try:
        before, after = asyncio.run(boot_then_answer())
    finally:
        repo_registry.reset_for_tests()
        registry_sources.reset_for_tests()
    assert before == ("", "")
    assert after == ("tracker-password", "repo-token")
    keyring.refresh.assert_awaited_once()


@pytest.mark.parametrize("root", [ROOT, ""])
def test_no_refresh_loop_runs_without_a_key_managers_root(
    monkeypatch: pytest.MonkeyPatch, root: str
) -> None:
    """Fails when a process whose sealing root is LOOM_SEALING_SECRET, or none, keeps a loop
    that never has anything to do."""
    monkeypatch.setattr(settings, "sealing_secret", root)
    refreshed = AsyncMock()
    monkeypatch.setattr(sealing, "refresh", refreshed)
    assert asyncio.run(sealing.start_refresh_loop()) is None
    refreshed.assert_not_awaited()


def test_unsealable_signing_keys_are_told_by_the_roots_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No remedy names LOOM_JWT_SECRET, and while the key manager has not answered the keys
    point at the `sealing_root` problem."""
    from server.observability.problems import _keyring_problems

    keyring = {"loaded": True, "signing_kid": "k1", "unsealable": ["k2"], "root_row": "match"}

    def told(state: str) -> Any:
        found = _keyring_problems(HealthState(keyring=keyring, sealing_state=state))
        return next(p for p in found if p.code == "signing_keys_unsealable")

    monkeypatch.setattr(settings, "sealing_secret", ROOT)
    held = told("ready")
    assert "LOOM_SEALING_SECRET or LOOM_SEALING_SECRET_PREVIOUS" in held.fix
    assert "LOOM_JWT_SECRET" not in held.message + held.fix
    # An RS256 key no root opens is refused as an HS256 one is: neither verifies here.
    assert "their tokens are refused" in held.message and "HS256" not in held.message
    waiting = told("unavailable")
    assert "`sealing_root`" in waiting.fix and "503" in waiting.message


def test_a_command_that_meets_the_unwrapped_root_ends_in_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every connected command opens the saved model configuration first: one sealed under
    the root the key manager has not unwrapped ends the command with exit 2 and the reason,
    not a traceback."""
    import argparse

    from server.cli import dispatch

    def command(_: argparse.Namespace) -> int:
        raise secrets_at_rest.SealingUnavailable()

    args = argparse.Namespace(cmd="tracker-feed", func=command)
    _key_manager(monkeypatch, "raise SystemExit(1)")
    assert dispatch._dispatch(args) == 2
    assert capsys.readouterr().err == f"  ✗ {secrets_at_rest.SealingUnavailable()}\n"
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    monkeypatch.setattr(settings, "sealing_secret", SIGNING)
    assert dispatch._dispatch(args) == 2
    assert "LOOM_SEALING_SECRET equals LOOM_JWT_SECRET" in capsys.readouterr().err


def test_a_code_command_unwraps_the_root_before_it_opens_the_model_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`model_command`, which every command that opens the saved model configuration enters
    (`loom code` among them, through `code_run._then_disconnect`), unwraps the key manager's
    root first, so a configuration sealed under the root opens."""
    from contextlib import asynccontextmanager

    from server.cli import _ch, code_run
    from server.code.app.index import repo_registry
    from server.core.model_work_gate import ModelWorkGate
    from server.insights.app import provider_command

    _key_manager(monkeypatch, f"import sys; sys.stdin.read(); print({ROOT!r})")
    seen: list[str] = []

    async def load() -> None:
        seen.append(sealing_state())

    @asynccontextmanager
    async def enrolled() -> Any:
        yield

    monkeypatch.setattr(provider_command, "participant_command", enrolled)
    monkeypatch.setattr(provider_command, "get_model_work_gate", ModelWorkGate)
    monkeypatch.setattr(provider_command, "_adopt_overrides", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_command, "load_active_configuration", load)
    monkeypatch.setattr("server.core.ch.get_client", object)
    monkeypatch.setattr(_ch, "connect_verified", AsyncMock())
    monkeypatch.setattr(code_run, "connect_declared", AsyncMock())
    monkeypatch.setattr(code_run, "disconnect", AsyncMock())
    monkeypatch.setattr(repo_registry, "refresh_db_repos", AsyncMock(return_value=[]))

    async def subcommand() -> int:
        return 0

    assert asyncio.run(code_run._then_disconnect(subcommand())) == 0
    assert seen == ["ready"]


def test_health_raises_a_refused_configuration_and_a_key_manager_that_has_not_answered() -> None:
    """A root that is held, or none with auth off, raises nothing; with auth on and no root
    the refusal readiness gives is named."""
    assert _sealing_problems(HealthState(sealing_state="none")) == []
    assert _sealing_problems(HealthState(sealing_state="ready")) == []
    (problem,) = _sealing_problems(HealthState(sealing_state="unavailable"))
    assert (problem.code, problem.severity) == ("sealing_root", "error")
    refused = HealthState(sealing_state="none", sealing_refusal=sealing.NO_ROOT)
    (problem,) = _sealing_problems(refused)
    assert (problem.code, problem.severity) == ("sealing_root", "error")
    assert sealing.NO_ROOT in problem.message

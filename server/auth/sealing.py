"""The sealing root in a Loom process (`server.core.secrets_at_rest`): the key manager's
unwrap of LOOM_SEALING_KMS_KEY and the readiness check that refuses a configuration.

LOOM_SEALING_SECRET is the root itself. LOOM_SEALING_KMS_KEY is the root wrapped by an
external key manager: LOOM_SEALING_KMS_COMMAND unwraps it, once per process, then on a
backoff after a failure. A key manager that does not answer leaves readiness green: every
seal or unseal that needs the root answers 503 `sealing_unavailable`, Health raises
`sealing_root`, and tokens and every other read keep serving. A snapshot a process loads
meanwhile holds the values under the root unopened and is read again once the key manager
answers (`on_unwrap`). A server with auth on and neither setting fails readiness: the
signing root opens no stored value."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Final

from server.core import readiness
from server.core.provider_keys import KEY_NAMES, RERANK_KEY_NAMES
from server.core.secrets_at_rest import (
    KMS_ROOT,
    configured,
    sealing_root,
    sealing_state,
    set_sealing_root,
)
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: one operator command, bounded so a hung key manager cannot hold boot
_UNWRAP_TIMEOUT_S: Final = 30
# not a setting: the waits between unwraps after a failure, so many sources never call the
# key manager more than once a step
_BACKOFF_S: Final = (30, 60, 120, 300, 600)
MIN_ROOT_BYTES: Final = 32
# An auth-on server with no sealing root opens no stored value, so it is refused.
NO_ROOT: Final = (
    "auth is on and no sealing root is set: set LOOM_SEALING_SECRET (or "
    "LOOM_SEALING_KMS_KEY); an upgrade from a release that sealed stored credentials under "
    "LOOM_JWT_SECRET runs `loom secrets reseal` on that release first"
)

_failures = 0
_retry_at = 0.0  # time.monotonic() before which no unwrap runs again
_unwrap_lock: asyncio.Lock | None = None
# Why the root the key manager answered was refused, once it was.
_refused: list[str] = []
# What reads stored values again once the key manager answers after a failure (`on_unwrap`).
_reopen: list[Callable[[], Awaitable[object]]] = []


async def unwrap_once(*, backoff: bool = True) -> None:
    """Unwrap LOOM_SEALING_KMS_KEY when it is configured and not yet unwrapped here: run
    LOOM_SEALING_KMS_COMMAND with the wrapped value on stdin; exit 0 and at least 32 bytes
    on stdout hold the root. Anything else leaves it unavailable, and the next refresh waits
    the next step of the backoff. With `backoff=False`, for a try ahead of the boot's own
    (`boot.require_embedder_before_enrolling`), a failure is not counted and the next
    refresh tries at once, unless the key manager did not answer within the bound: that is
    counted, so the next refresh waits the first backoff step. One run at a time per
    process. Logs the exit status only, never the command's output."""
    global _unwrap_lock, _failures, _retry_at
    if settings.sealing_secret or not settings.sealing_kms_key or sealing_root():
        return
    if _unwrap_lock is None:
        _unwrap_lock = asyncio.Lock()
    async with _unwrap_lock:
        if sealing_root():
            return
        try:
            root, hung = await _unwrapped(), False
        except TimeoutError:
            log.warning("the key manager did not answer within %d s", _UNWRAP_TIMEOUT_S)
            root, hung = "", True
        if root and (clash := _signing_clash(KMS_ROOT, root)):
            _refused[:] = [clash]
            log.error("sealing root refused: %s", clash)
            root = ""
        set_sealing_root(root)
        if root:
            _failures = 0
            return
        if not (backoff or hung):
            return
        _retry_at = time.monotonic() + _BACKOFF_S[min(_failures, len(_BACKOFF_S) - 1)]
        _failures += 1


async def _unwrapped() -> str:
    """The root the key manager answers, '' when it does not; TimeoutError when it does not
    answer within the bound."""
    try:
        argv = json.loads(settings.sealing_kms_command or "[]")
    except ValueError:
        argv = None
    if not argv or not all(isinstance(a, str) and a for a in argv):
        log.error("LOOM_SEALING_KMS_COMMAND is not a JSON array of the key manager's argv")
        return ""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_command_env(),
        )
    except OSError as e:
        log.warning("the key manager command did not start: %s", type(e).__name__)
        return ""
    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(str(settings.sealing_kms_key).encode()), timeout=_UNWRAP_TIMEOUT_S
        )
    finally:
        # Timed out or cancelled: no command keeps the wrapped root on its stdin.
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):  # it exited meanwhile
                proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        log.warning("the key manager command exited %s", proc.returncode)
        return ""
    root = out.decode("utf-8", errors="replace").strip()
    if len(root.encode()) < MIN_ROOT_BYTES:
        log.warning("the key manager answered a root shorter than %d bytes", MIN_ROOT_BYTES)
        return ""
    return root


def _command_env() -> dict[str, str]:
    """The key manager's environment: this process's without Loom's settings (`LOOM_*`, which
    hold the wrapped root, the signing roots and every store's password) and without the
    model providers' keys Loom reads under their vendors' names (`provider_keys`). What a
    key manager's client reads (PATH, its cloud credentials) stays."""
    withheld = {
        name for names in (*KEY_NAMES.values(), *RERANK_KEY_NAMES.values()) for name in names
    }
    return {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("LOOM_") and name not in withheld
    }


def on_unwrap(reopen: Callable[[], Awaitable[object]]) -> None:
    """Run `reopen` whenever the key manager unwraps the root after a failed unwrap: a
    snapshot of stored values read meanwhile holds those sealed under the root unopened."""
    if reopen not in _reopen:
        _reopen.append(reopen)


async def refresh() -> None:
    """Unwrap a key-manager root again once its backoff has passed, and read again what
    was loaded unopened meanwhile."""
    if sealing_state() == "unavailable" and time.monotonic() >= _retry_at:
        missed = _failures > 0
        await unwrap_once()
        if missed and sealing_root():
            for reopen in _reopen:
                try:
                    await reopen()
                except Exception as e:  # noqa: BLE001 — one snapshot's read must not stop the next
                    log.warning("reading a snapshot again after the unwrap failed: %s", e)


async def start_refresh_loop() -> asyncio.Task[None] | None:
    """Refresh now, so this process holds a key manager's root from its first request,
    then every `jwt_keyring_refresh_seconds`. None without LOOM_SEALING_KMS_KEY: a root set
    as LOOM_SEALING_SECRET, or none, never changes in a process."""
    from server.core.ch import set_query_tag

    if not settings.sealing_kms_key:
        return None
    await refresh()

    async def _run() -> None:
        set_query_tag("sealing.refresh")
        while True:
            await asyncio.sleep(max(1.0, float(settings.jwt_keyring_refresh_seconds)))
            try:
                await refresh()
            except Exception as e:  # noqa: BLE001 — the loop keeps the last answer and tries again
                log.warning("sealing root refresh failed: %s", type(e).__name__)

    return asyncio.get_running_loop().create_task(_run(), name="loom-sealing-refresh")


def _signing_clash(name: str, root: str) -> str:
    """Why `root` cannot seal: it equals the signing root while auth is on. With auth off a
    token grants nothing a call without one lacks, so a sealing root equal to the signing
    root opens nothing more to whoever holds it."""
    signing = str(settings.jwt_secret)
    if not settings.auth_actually_required() or not signing:
        return ""
    if hmac.compare_digest(root.encode(), signing.encode()):
        return f"{name} equals LOOM_JWT_SECRET: the sealing root must differ from the signing root"
    return ""


def configuration_refusal() -> str:
    """Why this process's sealing configuration is refused, '' when it is not. A key
    manager that has not answered is no refusal."""
    if not configured():
        return NO_ROOT if settings.auth_actually_required() else ""
    if settings.sealing_secret and settings.sealing_kms_key:
        return "set LOOM_SEALING_SECRET or LOOM_SEALING_KMS_KEY, not both"
    if settings.sealing_kms_key and not settings.sealing_kms_command:
        return "LOOM_SEALING_KMS_KEY needs LOOM_SEALING_KMS_COMMAND"
    if settings.sealing_secret and len(str(settings.sealing_secret).encode()) < MIN_ROOT_BYTES:
        return f"LOOM_SEALING_SECRET is shorter than {MIN_ROOT_BYTES} bytes"
    roots = (
        ("LOOM_SEALING_SECRET", str(settings.sealing_secret)),
        ("LOOM_SEALING_SECRET_PREVIOUS", str(settings.sealing_secret_previous)),
    )
    for name, root in roots:
        if root and (clash := _signing_clash(name, root)):
            return clash
    return _refused[0] if _refused else ""


def readiness_check() -> readiness.CheckResult:
    """Required and a startup gate: refuses a configuration, an auth-on server with no
    sealing root among them, never a key manager outage."""
    refusal = configuration_refusal()
    return readiness.result(not refusal, refusal)


def _reset_for_tests() -> None:
    global _failures, _retry_at, _unwrap_lock
    _failures, _retry_at, _unwrap_lock = 0, 0.0, None
    _refused.clear()
    _reopen.clear()

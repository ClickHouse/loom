"""Unit tests verifying rate-limited reads preserve failure warnings after private work."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import tempfile
import time
import types
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def _load_isolated(rel_path: str, mod_name: str, stubs: dict[str, types.ModuleType]):
    """Load a module under a private name so real sys.modules entries are never mutated."""
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {**stubs, mod_name: module}):
        spec.loader.exec_module(module)
    return module


def _stub_diagnostics(is_public_box: list[bool]) -> types.ModuleType:
    mod = types.ModuleType("server.core.diagnostics")
    mod.public_diagnostics = lambda: is_public_box[0]
    return mod


class _BoundedCache:
    def __init__(self, *args, maxsize: int = 10_000, **kwargs):
        self._maxsize = maxsize
        self._d: OrderedDict = OrderedDict()

    def get(self, k):
        return self._d.get(k)

    def put(self, k, v):
        if k in self._d:
            self._d.move_to_end(k)
        self._d[k] = v
        while len(self._d) > self._maxsize:
            self._d.popitem(last=False)

    def clear(self):
        self._d.clear()

    def __len__(self) -> int:
        return len(self._d)


def _identity_stubs(is_public: list[bool]) -> dict[str, types.ModuleType]:
    errors_mod = types.ModuleType("server.core.errors")
    errors_mod.BackendUnavailableError = type("BackendUnavailableError", (Exception,), {})
    settings_mod = types.ModuleType("server.settings")
    settings_mod.settings = types.SimpleNamespace()
    catalog_mod = types.ModuleType("server.settings.catalog")
    catalog_mod.IDENTITY_PLACEHOLDER = ""
    ttl_mod = types.ModuleType("server.core.ttl_cache")
    ttl_mod.TtlCache = _BoundedCache
    return {
        "server.core.diagnostics": _stub_diagnostics(is_public),
        "server.core.errors": errors_mod,
        "server.settings": settings_mod,
        "server.settings.catalog": catalog_mod,
        "server.core.ttl_cache": ttl_mod,
    }


def _gateway_stubs(
    is_public: list[bool], settings_obj: types.SimpleNamespace, client_obj=None
) -> dict[str, types.ModuleType]:
    httpx_mod = types.ModuleType("httpx")
    httpx_mod.HTTPError = type("HTTPError", (Exception,), {})
    httpx_mod.TransportError = type("TransportError", (httpx_mod.HTTPError,), {})
    httpx_mod.Request = type("Request", (), {})
    client_mod = types.ModuleType("server.clients._http")
    client_mod.refuse_off_gateway = lambda url: None
    if client_obj is not None:
        client_mod.get_model_client = lambda: client_obj
    errors_mod = types.ModuleType("server.core.errors")
    errors_mod.LoomServerError = type("LoomServerError", (Exception,), {})
    errors_mod.ModelCallDeferred = type("ModelCallDeferred", (Exception,), {})
    errors_mod.ModelCallRefused = type("ModelCallRefused", (Exception,), {})
    settings_mod = types.ModuleType("server.settings")
    settings_mod.settings = settings_obj
    catalog_mod = types.ModuleType("server.settings.catalog")
    catalog_mod.IDENTITY_REFUSAL_FIELDS = ()
    catalog_mod.url_host = lambda url: ""
    ttl_mod = types.ModuleType("server.core.ttl_cache")
    ttl_mod.TtlCache = _BoundedCache
    return {
        "httpx": httpx_mod,
        "server.core.diagnostics": _stub_diagnostics(is_public),
        "server.clients._http": client_mod,
        "server.core.errors": errors_mod,
        "server.settings": settings_mod,
        "server.settings.catalog": catalog_mod,
        "server.core.ttl_cache": ttl_mod,
    }


class TestPrivateReadWarning(unittest.IsolatedAsyncioTestCase):
    async def test_polled_copy_re_reads_once_on_first_public_call_after_private_failure(
        self,
    ) -> None:
        is_public = [False]
        pc = _load_isolated(
            "server/core/polled_copy.py",
            "_test_isolated_polled_copy",
            {"server.core.diagnostics": _stub_diagnostics(is_public)},
        )
        calls = 0

        async def read() -> str:
            nonlocal calls
            calls += 1
            raise RuntimeError("store down")

        copy = pc.PolledCopy("policy", read, logging.getLogger("test.polled_copy"))
        copy._reset_for_tests("cached", read_age_s=1.0, due_in_s=0.0)

        self.assertEqual(await copy.get(refresh_s=60.0, max_stale_s=300.0), "cached")
        self.assertEqual(calls, 1)
        self.assertTrue(copy._warn_pending)

        self.assertEqual(await copy.get(refresh_s=60.0, max_stale_s=300.0), "cached")
        self.assertEqual(calls, 1)

        is_public[0] = True
        with self.assertLogs("test.polled_copy", level="WARNING") as cm:
            self.assertEqual(await copy.get(refresh_s=60.0, max_stale_s=300.0), "cached")
        self.assertEqual(calls, 2)
        self.assertFalse(copy._warn_pending)
        self.assertTrue(any("store down" in line for line in cm.output))

        self.assertEqual(await copy.get(refresh_s=60.0, max_stale_s=300.0), "cached")
        self.assertEqual(calls, 2)

    async def test_identity_kept_read_retries_once_on_first_public_call(self) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            "_test_isolated_identity_single",
            _identity_stubs(is_public),
        )
        ident._reset_for_tests()
        key = ("owner", "org", "ns")
        ident._kept.put(key, (0.0, "agent-a", False))
        calls = 0

        async def failing_read() -> str:
            nonlocal calls
            calls += 1
            raise RuntimeError("db timeout")

        self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
        self.assertEqual(calls, 1)
        self.assertTrue(ident._kept.get(key)[2])

        self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
        self.assertEqual(calls, 1)

        is_public[0] = True
        with self.assertLogs(ident.log.name, level="WARNING") as cm:
            self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
        self.assertEqual(calls, 2)
        self.assertFalse(ident._kept.get(key)[2])
        self.assertTrue(any("db timeout" in line for line in cm.output))

        self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
        self.assertEqual(calls, 2)

    async def test_identity_overlapping_public_callers_enter_read_once(self) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            "_test_isolated_identity_overlap",
            _identity_stubs(is_public),
        )
        ident._reset_for_tests()
        key = ("owner", "org", "ns-overlap")
        ident._kept.put(key, (0.0, "agent-a", False))
        calls = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_failing_read() -> str:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            raise RuntimeError("db timeout")

        # Seed pending warning under private work.
        async def immediate_fail() -> str:
            raise RuntimeError("private fail")

        self.assertEqual(await ident._kept_read(key, immediate_fail, "ns"), "agent-a")
        self.assertTrue(ident._kept.get(key)[2])

        is_public[0] = True
        with self.assertLogs(ident.log.name, level="WARNING") as cm:
            first = asyncio.create_task(ident._kept_read(key, slow_failing_read, "ns"))
            await entered.wait()
            peers = [
                asyncio.create_task(ident._kept_read(key, slow_failing_read, "ns"))
                for _ in range(7)
            ]
            peer_results = await asyncio.gather(*peers)
            release.set()
            first_result = await first

        self.assertEqual(first_result, "agent-a")
        self.assertEqual(peer_results, ["agent-a"] * 7)
        self.assertEqual(calls, 1)
        self.assertEqual(len(cm.output), 1)
        self.assertFalse(ident._kept.get(key)[2])

    async def test_identity_cancelled_public_retry_restores_pending_flag(self) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            "_test_isolated_identity_cancel",
            _identity_stubs(is_public),
        )
        ident._reset_for_tests()
        key = ("owner", "org", "ns-cancel")
        ident._kept.put(key, (0.0, "agent-a", False))

        async def immediate_fail() -> str:
            raise RuntimeError("private fail")

        await ident._kept_read(key, immediate_fail, "ns")
        self.assertTrue(ident._kept.get(key)[2])

        entered = asyncio.Event()
        block = asyncio.Event()

        async def hanging_read() -> str:
            entered.set()
            await block.wait()
            return "never"

        is_public[0] = True
        task = asyncio.create_task(ident._kept_read(key, hanging_read, "ns"))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(ident._kept.get(key)[2])

    async def test_identity_cancelled_retry_does_not_overwrite_newer_entry(self) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            "_test_isolated_identity_cancel_newer",
            _identity_stubs(is_public),
        )
        ident._reset_for_tests()
        key = ("owner", "org", "ns-cancel-newer")
        ident._kept.put(key, (0.0, "agent-old", False))

        async def immediate_fail() -> str:
            raise RuntimeError("private fail")

        await ident._kept_read(key, immediate_fail, "ns")
        self.assertTrue(ident._kept.get(key)[2])

        entered = asyncio.Event()
        block = asyncio.Event()

        async def hanging_read() -> str:
            entered.set()
            await block.wait()
            return "never"

        is_public[0] = True
        task = asyncio.create_task(ident._kept_read(key, hanging_read, "ns"))
        await entered.wait()
        newer = (time.monotonic() + 10.0, "agent-new", False)
        ident._kept.put(key, newer)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIs(ident._kept.get(key), newer)

    async def _assert_retry_completion_preserves_newer_entry(self, outcome: str) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            f"_test_isolated_identity_owner_{outcome}",
            _identity_stubs(is_public),
        )
        ident._reset_for_tests()
        key = ("owner", "org", f"ns-owner-{outcome}")
        ident._kept.put(key, (0.0, "agent-old", False))

        async def immediate_fail() -> str:
            raise RuntimeError("private fail")

        await ident._kept_read(key, immediate_fail, "ns")
        self.assertTrue(ident._kept.get(key)[2])

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_read() -> str:
            entered.set()
            await release.wait()
            if outcome == "error":
                raise RuntimeError("retry fail")
            return "agent-stale-retry"

        is_public[0] = True
        task = asyncio.create_task(ident._kept_read(key, slow_read, "ns"))
        await entered.wait()
        newer = (time.monotonic() + 10.0, "agent-new", False)
        ident._kept.put(key, newer)
        release.set()
        if outcome == "error":
            with self.assertLogs(ident.log.name, level="WARNING"):
                await task
        else:
            await task
        self.assertIs(ident._kept.get(key), newer)

    async def test_identity_retry_completion_does_not_overwrite_newer_entry(self) -> None:
        for outcome in ("success", "error"):
            with self.subTest(outcome=outcome):
                await self._assert_retry_completion_preserves_newer_entry(outcome)

    async def test_identity_delayed_private_refresh_does_not_overwrite_public_retry(self) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            "_test_isolated_identity_delayed_private",
            _identity_stubs(is_public),
        )
        ident._reset_for_tests()
        key = ("owner", "org", "ns-delayed-private")
        ident._kept.put(key, (0.0, "old", False))

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_private_fail() -> str:
            entered.set()
            await release.wait()
            raise RuntimeError("delayed private fail")

        async def fast_private_fail() -> str:
            raise RuntimeError("fast private fail")

        async def public_ok() -> str:
            return "new"

        delayed = asyncio.create_task(ident._kept_read(key, slow_private_fail, "ns"))
        await entered.wait()
        await ident._kept_read(key, fast_private_fail, "ns")
        self.assertTrue(ident._kept.get(key)[2])

        is_public[0] = True
        self.assertEqual(await ident._kept_read(key, public_ok, "ns"), "new")
        stored = ident._kept.get(key)
        self.assertEqual(stored[1], "new")
        self.assertFalse(stored[2])

        is_public[0] = False
        release.set()
        await delayed
        self.assertIs(ident._kept.get(key), stored)

    async def test_identity_warning_state_evicts_with_bounded_cache(self) -> None:
        is_public = [False]
        ident = _load_isolated(
            "server/llm/identity.py",
            "_test_isolated_identity_evict",
            _identity_stubs(is_public),
        )
        ident._kept = _BoundedCache(maxsize=3)

        async def immediate_fail() -> str:
            raise RuntimeError("private fail")

        for i in range(5):
            k = ("owner", "org", f"ns-{i}")
            ident._kept.put(k, (0.0, f"val-{i}", False))
            await ident._kept_read(k, immediate_fail, f"ns-{i}")

        self.assertEqual(len(ident._kept), 3)
        self.assertIsNone(ident._kept.get(("owner", "org", "ns-0")))
        self.assertIsNone(ident._kept.get(("owner", "org", "ns-1")))
        self.assertFalse(hasattr(ident, "_warn_pending"))

    async def test_gateway_workload_bearer_retries_once_on_first_public_call(self) -> None:
        is_public = [False]
        with tempfile.TemporaryDirectory() as td:
            missing_file = str(Path(td) / "missing.token")
            gw = _load_isolated(
                "server/llm/gateway.py",
                "_test_isolated_gateway_bearer",
                _gateway_stubs(
                    is_public,
                    types.SimpleNamespace(
                        inference_workload_token_file=missing_file,
                        inference_workload_token_mode="bearer",
                        inference_token_url="",
                    ),
                ),
            )
            gw._reset_for_tests()
            gw._file_token = "old-token"
            gw._file_read_at = 0.0

            self.assertEqual(await gw._workload_bearer(), "old-token")
            self.assertTrue(gw._file_warn_pending)

            is_public[0] = True
            with self.assertLogs(gw.log.name, level="WARNING") as cm:
                self.assertEqual(await gw._workload_bearer(), "old-token")
            self.assertFalse(gw._file_warn_pending)
            self.assertTrue(any("could not be read" in line for line in cm.output))

    async def test_gateway_renew_retries_once_on_first_public_call(self) -> None:
        is_public = [False]
        calls = 0

        class _FailingClient:
            async def post(self, *args, **kwargs):
                nonlocal calls
                calls += 1
                raise OSError("refused")

        stubs = _gateway_stubs(
            is_public,
            types.SimpleNamespace(
                inference_workload_token_mode="",
                inference_token_url="https://gw.example/token",
                inference_token_scope="",
                inference_token_exchange_timeout_s=5.0,
            ),
            client_obj=_FailingClient(),
        )
        gw = _load_isolated(
            "server/llm/gateway.py",
            "_test_isolated_gateway_renew",
            stubs,
        )
        gw._reset_for_tests()
        gw._token = "cached-token"
        gw._expires_at = time.time() + 600.0
        gw._renew_at = 0.0

        async def _fake_id_token() -> str:
            return "id-tok"

        gw._identity_token = _fake_id_token

        with patch.dict(sys.modules, {"server.clients._http": stubs["server.clients._http"]}):
            self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 1)
            self.assertTrue(gw._renew_warn_pending)

            self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 1)

            is_public[0] = True
            with self.assertLogs(gw.log.name, level="WARNING") as cm:
                self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 2)
            self.assertFalse(gw._renew_warn_pending)
            self.assertTrue(any("token exchange failed" in line for line in cm.output))

            self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()

"""Unit tests verifying rate-limited reads preserve failure warnings after private work."""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def _stub_diagnostics(is_public_box: list[bool]) -> types.ModuleType:
    mod = types.ModuleType("server.core.diagnostics")
    mod.public_diagnostics = lambda: is_public_box[0]
    return mod


class TestPrivateReadWarning(unittest.IsolatedAsyncioTestCase):
    async def test_polled_copy_re_reads_once_on_first_public_call_after_private_failure(
        self,
    ) -> None:
        is_public = [False]
        with patch.dict(sys.modules, {"server.core.diagnostics": _stub_diagnostics(is_public)}):
            import importlib

            import server.core.polled_copy as pc

            importlib.reload(pc)
            calls = 0

            async def read() -> str:
                nonlocal calls
                calls += 1
                raise RuntimeError("store down")

            copy = pc.PolledCopy("policy", read, logging.getLogger("test.polled_copy"))
            copy._reset_for_tests("cached", read_age_s=1.0, due_in_s=0.0)

            # First failure happens under private work: warning suppressed, stamp kept.
            value = await copy.get(refresh_s=60.0, max_stale_s=300.0)
            self.assertEqual(value, "cached")
            self.assertEqual(calls, 1)
            self.assertTrue(copy._warn_pending)

            # A second private call inside the interval respects the rate limit.
            value = await copy.get(refresh_s=60.0, max_stale_s=300.0)
            self.assertEqual(value, "cached")
            self.assertEqual(calls, 1)

            # First public call retries once, logs the warning, and clears the flag.
            is_public[0] = True
            with self.assertLogs("test.polled_copy", level="WARNING") as cm:
                value = await copy.get(refresh_s=60.0, max_stale_s=300.0)
            self.assertEqual(value, "cached")
            self.assertEqual(calls, 2)
            self.assertFalse(copy._warn_pending)
            self.assertTrue(any("store down" in line for line in cm.output))

            # Next public call inside the interval serves the copy without re-reading.
            value = await copy.get(refresh_s=60.0, max_stale_s=300.0)
            self.assertEqual(value, "cached")
            self.assertEqual(calls, 2)

    async def test_identity_kept_read_retries_once_on_first_public_call(self) -> None:
        is_public = [False]
        errors_mod = types.ModuleType("server.core.errors")
        errors_mod.BackendUnavailableError = type("BackendUnavailableError", (Exception,), {})
        settings_mod = types.ModuleType("server.settings")
        settings_mod.settings = types.SimpleNamespace()
        catalog_mod = types.ModuleType("server.settings.catalog")
        catalog_mod.IDENTITY_PLACEHOLDER = ""
        ttl_mod = types.ModuleType("server.core.ttl_cache")

        class _TtlCache:
            def __init__(self, *args, **kwargs):
                self._d = {}

            def get(self, k):
                return self._d.get(k)

            def put(self, k, v):
                self._d[k] = v

            def clear(self):
                self._d.clear()

        ttl_mod.TtlCache = _TtlCache

        stubs = {
            "server.core.diagnostics": _stub_diagnostics(is_public),
            "server.core.errors": errors_mod,
            "server.settings": settings_mod,
            "server.settings.catalog": catalog_mod,
            "server.core.ttl_cache": ttl_mod,
        }
        with patch.dict(sys.modules, stubs):
            import importlib

            import server.llm.identity as ident

            importlib.reload(ident)
            ident._reset_for_tests()
            key = ("owner", "org", "ns")
            ident._kept.put(key, (0.0, "agent-a"))
            calls = 0

            async def failing_read() -> str:
                nonlocal calls
                calls += 1
                raise RuntimeError("db timeout")

            # Private call fails: copy serves, flag set.
            self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
            self.assertEqual(calls, 1)
            self.assertIn(key, ident._warn_pending)

            # Second private call stays rate-limited.
            self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
            self.assertEqual(calls, 1)

            # First public call retries once, logs warning, clears flag.
            is_public[0] = True
            with self.assertLogs(ident.log.name, level="WARNING") as cm:
                self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
            self.assertEqual(calls, 2)
            self.assertNotIn(key, ident._warn_pending)
            self.assertTrue(any("db timeout" in line for line in cm.output))

            # Next public call stays rate-limited.
            self.assertEqual(await ident._kept_read(key, failing_read, "ns"), "agent-a")
            self.assertEqual(calls, 2)

    async def test_gateway_workload_bearer_retries_once_on_first_public_call(self) -> None:
        is_public = [False]
        with tempfile.TemporaryDirectory() as td:
            missing_file = str(Path(td) / "missing.token")
            client_mod = types.ModuleType("server.clients._http")
            client_mod.refuse_off_gateway = lambda url: None
            errors_mod = types.ModuleType("server.core.errors")
            errors_mod.LoomServerError = type("LoomServerError", (Exception,), {})
            errors_mod.ModelCallDeferred = type("ModelCallDeferred", (Exception,), {})
            errors_mod.ModelCallRefused = type("ModelCallRefused", (Exception,), {})
            settings_mod = types.ModuleType("server.settings")
            settings_mod.settings = types.SimpleNamespace(
                inference_workload_token_file=missing_file,
                inference_workload_token_mode="bearer",
                inference_token_url="",
            )
            catalog_mod = types.ModuleType("server.settings.catalog")
            catalog_mod.IDENTITY_REFUSAL_FIELDS = ()
            catalog_mod.url_host = lambda url: ""
            ttl_mod = types.ModuleType("server.core.ttl_cache")
            ttl_mod.TtlCache = lambda *a, **kw: {}

            httpx_mod = types.ModuleType("httpx")
            httpx_mod.HTTPError = type("HTTPError", (Exception,), {})
            httpx_mod.TransportError = type("TransportError", (httpx_mod.HTTPError,), {})
            httpx_mod.Request = type("Request", (), {})

            stubs = {
                "httpx": httpx_mod,
                "server.core.diagnostics": _stub_diagnostics(is_public),
                "server.clients._http": client_mod,
                "server.core.errors": errors_mod,
                "server.settings": settings_mod,
                "server.settings.catalog": catalog_mod,
                "server.core.ttl_cache": ttl_mod,
            }
            with patch.dict(sys.modules, stubs):
                import importlib

                import server.llm.gateway as gw

                importlib.reload(gw)
                gw._reset_for_tests()
                gw._file_token = "old-token"
                gw._file_read_at = 0.0

                # Private call fails to read missing file: old token serves, flag set.
                self.assertEqual(await gw._workload_bearer(), "old-token")
                self.assertTrue(gw._file_warn_pending)

                # First public call retries once, logs warning, clears flag.
                is_public[0] = True
                with self.assertLogs(gw.log.name, level="WARNING") as cm:
                    self.assertEqual(await gw._workload_bearer(), "old-token")
                self.assertFalse(gw._file_warn_pending)
                self.assertTrue(any("could not be read" in line for line in cm.output))

    async def test_gateway_renew_retries_once_on_first_public_call(self) -> None:
        import time

        is_public = [False]
        calls = 0

        class _FailingClient:
            async def post(self, *args, **kwargs):
                nonlocal calls
                calls += 1
                raise OSError("refused")

        httpx_mod = types.ModuleType("httpx")
        httpx_mod.HTTPError = type("HTTPError", (Exception,), {})
        httpx_mod.TransportError = type("TransportError", (httpx_mod.HTTPError,), {})
        httpx_mod.Request = type("Request", (), {})
        client_mod = types.ModuleType("server.clients._http")
        client_mod.refuse_off_gateway = lambda url: None
        client_mod.get_model_client = lambda: _FailingClient()
        errors_mod = types.ModuleType("server.core.errors")
        errors_mod.LoomServerError = type("LoomServerError", (Exception,), {})
        errors_mod.ModelCallDeferred = type("ModelCallDeferred", (Exception,), {})
        errors_mod.ModelCallRefused = type("ModelCallRefused", (Exception,), {})
        settings_mod = types.ModuleType("server.settings")
        settings_mod.settings = types.SimpleNamespace(
            inference_workload_token_mode="",
            inference_token_url="https://gw.example/token",
            inference_token_scope="",
            inference_token_exchange_timeout_s=5.0,
        )
        catalog_mod = types.ModuleType("server.settings.catalog")
        catalog_mod.IDENTITY_REFUSAL_FIELDS = ()
        catalog_mod.url_host = lambda url: ""
        ttl_mod = types.ModuleType("server.core.ttl_cache")
        ttl_mod.TtlCache = lambda *a, **kw: {}

        stubs = {
            "httpx": httpx_mod,
            "server.core.diagnostics": _stub_diagnostics(is_public),
            "server.clients._http": client_mod,
            "server.core.errors": errors_mod,
            "server.settings": settings_mod,
            "server.settings.catalog": catalog_mod,
            "server.core.ttl_cache": ttl_mod,
        }
        with patch.dict(sys.modules, stubs):
            import importlib

            import server.llm.gateway as gw

            importlib.reload(gw)
            gw._reset_for_tests()
            gw._token = "cached-token"
            gw._expires_at = time.time() + 600.0
            gw._renew_at = 0.0

            async def _fake_id_token() -> str:
                return "id-tok"

            gw._identity_token = _fake_id_token

            # Private call fails: token serves, rate limit set, warning pending.
            self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 1)
            self.assertTrue(gw._renew_warn_pending)

            # Second private call stays rate-limited.
            self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 1)

            # First public call retries once, logs warning, clears flag.
            is_public[0] = True
            with self.assertLogs(gw.log.name, level="WARNING") as cm:
                self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 2)
            self.assertFalse(gw._renew_warn_pending)
            self.assertTrue(any("token exchange failed" in line for line in cm.output))

            # Next public call stays rate-limited.
            self.assertEqual(await gw.bearer("", "https://gw.example/v1"), "cached-token")
            self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()

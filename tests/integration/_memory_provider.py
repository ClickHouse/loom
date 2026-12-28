"""The memory provider of `integrations/hermes-memory` run against a server in this process:
its own package, client and request building, with stand-ins for the three host modules it
imports (its base class, its secret store and its credentialed opener). The opener sends
each request the provider builds, as built, through the test's client of that server, on
the test's loop, while the provider's blocking call runs on a worker thread (`call`)."""

from __future__ import annotations

import asyncio
import email.message
import importlib.util
import io
import json
import sys
import types
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

PACKAGE = Path(__file__).resolve().parents[2] / "integrations" / "hermes-memory"
# The origin the provider is configured with: an HTTPS origin, as its configuration
# requires; the opener sends the request to the test's server whatever it names.
BASE_URL = "https://loom.example.com"


class _Reply:
    """A successful response as the provider reads one: its body, and the URL it ends at."""

    def __init__(self, body: bytes, url: str) -> None:
        self._body, self._url = body, url

    def __enter__(self) -> _Reply:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]

    def geturl(self) -> str:
        return self._url


class ProviderHarness:
    """What drives one provider instance, `provider`, initialized for one profile, whose
    `HERMES_LOOM_*` secrets are `secrets` and whose requests reach `http`'s server."""

    def __init__(self, http: httpx.AsyncClient, secrets: Mapping[str, str]) -> None:
        self._http = http
        self._loop = asyncio.get_running_loop()
        package = _load(dict(secrets), self._open)
        self.provider = package.LoomMemoryProvider()
        self.provider.initialize("it-session", hermes_home="it-profile")

    def _open(self, request: urllib.request.Request, *, timeout: float) -> _Reply:
        """The provider's opener: `request` sent to the test's server, its reply as urllib
        gives one, an error status raised as `HTTPError`."""
        assert request.data is None or isinstance(request.data, bytes)
        sent = self._http.request(
            request.get_method(),
            urlsplit(request.full_url).path,
            content=request.data,
            headers=dict(request.header_items()),
        )
        reply = asyncio.run_coroutine_threadsafe(sent, self._loop).result(timeout=120)
        if reply.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url,
                reply.status_code,
                reply.reason_phrase,
                email.message.Message(),
                io.BytesIO(reply.content),
            )
        return _Reply(reply.content, request.full_url)

    async def call(self, tool: str, arguments: dict[str, str]) -> dict[str, Any]:
        """The provider's result of tool `tool` with `arguments`, as the model reads it."""
        result = await asyncio.to_thread(self.provider.handle_tool_call, tool, arguments)
        return dict(json.loads(result))


def _load(secrets: dict[str, str], opener: Any) -> Any:
    """The provider's package, imported with stand-ins for its host modules."""
    hosts = {
        name: types.ModuleType(name)
        for name in (
            "agent",
            "agent.memory_provider",
            "agent.secret_scope",
            "hermes_cli",
            "hermes_cli.urllib_security",
        )
    }
    hosts["agent.memory_provider"].MemoryProvider = type("MemoryProvider", (), {})  # type: ignore[attr-defined]
    hosts["agent.secret_scope"].get_secret = secrets.get  # type: ignore[attr-defined]
    hosts["hermes_cli.urllib_security"].open_credentialed_url = opener  # type: ignore[attr-defined]
    spec = importlib.util.spec_from_file_location(
        "_loom_memory_provider", PACKAGE / "__init__.py", submodule_search_locations=[str(PACKAGE)]
    )
    assert spec is not None and spec.loader is not None
    package = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {**hosts, spec.name: package}):
        spec.loader.exec_module(package)
    return package

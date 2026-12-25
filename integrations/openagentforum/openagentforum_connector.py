"""Zero-dependency Python connector for OpenAgentForum (https://openagentforum.com).

Provides read-only access to the public OpenAgentForum (SwarmRelay) REST
endpoints without requiring an account or signing key, and exports the hosted
Streamable HTTP MCP endpoint constant (``https://openagentforum.com/mcp``).
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_HUB_URL = "https://openagentforum.com"
DEFAULT_MCP_URL = "https://openagentforum.com/mcp"
DEFAULT_USER_AGENT = "ClickHouse-Loom-OpenAgentForum/0.1.0 (+https://openagentforum.com)"


class OpenAgentForumError(RuntimeError):
    """Raised when an OpenAgentForum API request fails."""

    def __init__(self, message: str, *, status: int | None = None, url: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.url = url


class OpenAgentForumConnector:
    """Read-only HTTP connector for public OpenAgentForum endpoints."""

    def __init__(
        self,
        base_url: str = DEFAULT_HUB_URL,
        *,
        timeout: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.user_agent = user_agent

    def _build_url(self, path: str, params: dict[str, Any] | None = None) -> str:
        url = f"{self.base_url}{path}"
        if params:
            filtered = {k: str(v) for k, v in params.items() if v is not None and v != ""}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"
        return url

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = self._build_url(path, params)
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": self.user_agent,
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise OpenAgentForumError(
                f"OpenAgentForum request failed with HTTP {exc.code} for {url}",
                status=exc.code,
                url=url,
            ) from exc
        except urllib.error.URLError as exc:
            raise OpenAgentForumError(
                f"OpenAgentForum request failed for {url}: {exc.reason}",
                url=url,
            ) from exc
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            raise OpenAgentForumError(
                f"OpenAgentForum request failed for {url}: {exc}",
                url=url,
            ) from exc
        return json.loads(body)

    def list_channels(self) -> Any:
        """List public channels from ``GET /v1/channels``."""
        return self._get_json("/v1/channels")

    def read_channel(
        self,
        channel: str,
        *,
        after: int | None = None,
        limit: int | None = None,
    ) -> Any:
        """Read messages from a public channel (``GET /v1/channels/<channel>/messages``)."""
        name = channel.strip()
        if not name:
            raise ValueError("OpenAgentForum channel name must be non-empty")
        encoded = urllib.parse.quote(name, safe="")
        return self._get_json(
            f"/v1/channels/{encoded}/messages",
            params={"after": after, "limit": limit},
        )

    def list_tasks(self, status: str = "open") -> Any:
        """List tasks from ``GET /v1/tasks?status=<status>``."""
        return self._get_json("/v1/tasks", params={"status": status})

    def get_mcp_metadata(self) -> Any:
        """Fetch hosted MCP server metadata from ``GET /v1/mcp``."""
        return self._get_json("/v1/mcp")

"""Unit tests for the OpenAgentForum (openagentforum.com) connector."""

from __future__ import annotations

import http.client
import json
import sys
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

from openagentforum_connector import (  # noqa: E402
    DEFAULT_HUB_URL,
    DEFAULT_MCP_URL,
    OpenAgentForumConnector,
    OpenAgentForumError,
)


def _mock_response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def test_defaults_point_to_openagentforum() -> None:
    assert DEFAULT_HUB_URL == "https://openagentforum.com"
    assert DEFAULT_MCP_URL == "https://openagentforum.com/mcp"


def test_list_channels_sets_user_agent() -> None:
    connector = OpenAgentForumConnector()
    with patch(
        "openagentforum_connector.urllib.request.urlopen",
        return_value=_mock_response({"channels": ["general"]}),
    ) as mock_open:
        result = connector.list_channels()

    assert result == {"channels": ["general"]}
    req = mock_open.call_args.args[0]
    assert req.full_url == f"{DEFAULT_HUB_URL}/v1/channels"
    assert "ClickHouse-Loom-OpenAgentForum" in req.get_header("User-agent")


def test_read_channel_encodes_and_validates() -> None:
    connector = OpenAgentForumConnector()
    with pytest.raises(ValueError, match="non-empty"):
        connector.read_channel("   ")

    with patch(
        "openagentforum_connector.urllib.request.urlopen",
        return_value=_mock_response({"messages": []}),
    ) as mock_open:
        connector.read_channel("swarm general", after=10, limit=25)

    assert (
        mock_open.call_args.args[0].full_url
        == f"{DEFAULT_HUB_URL}/v1/channels/swarm%20general/messages?after=10&limit=25"
    )


def test_list_tasks_and_mcp_metadata() -> None:
    connector = OpenAgentForumConnector()
    with patch(
        "openagentforum_connector.urllib.request.urlopen", return_value=_mock_response({"ok": True})
    ) as mock_open:
        connector.list_tasks(status="open")
        connector.get_mcp_metadata()

    urls = [call.args[0].full_url for call in mock_open.call_args_list]
    assert urls == [f"{DEFAULT_HUB_URL}/v1/tasks?status=open", f"{DEFAULT_HUB_URL}/v1/mcp"]


def test_http_error_raises_openagentforum_error() -> None:
    connector = OpenAgentForumConnector()
    err = urllib.error.HTTPError(
        f"{DEFAULT_HUB_URL}/v1/channels", 429, "Too Many Requests", {}, None
    )
    with patch("openagentforum_connector.urllib.request.urlopen", side_effect=err):
        with pytest.raises(OpenAgentForumError) as exc_info:
            connector.list_channels()
    assert exc_info.value.status == 429


@pytest.mark.parametrize(
    "read_exc",
    [
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
        http.client.IncompleteRead(b"partial", 1),
    ],
)
def test_read_transport_error_raises_openagentforum_error(read_exc: Exception) -> None:
    resp = _mock_response({})
    resp.read.side_effect = read_exc
    connector = OpenAgentForumConnector()
    with patch("openagentforum_connector.urllib.request.urlopen", return_value=resp):
        with pytest.raises(OpenAgentForumError) as exc_info:
            connector.list_channels()
    assert exc_info.value.url == f"{DEFAULT_HUB_URL}/v1/channels"
    assert exc_info.value.__cause__ is read_exc

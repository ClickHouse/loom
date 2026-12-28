"""The adapter for the first chat platform: socket-mode events and its Web API."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import httpx

from loom_chat_app.adapters.slack.adapter import SlackAdapter
from loom_chat_app.adapters.slack.blocks import LIMITS, render
from loom_chat_app.adapters.slack.calls import WebApi

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

__all__ = ["LIMITS", "REQUIRED_CREDENTIALS", "SlackAdapter", "factory", "render"]

# The bot token answers and reads; the app-level token opens the event connection.
REQUIRED_CREDENTIALS: Final = ("bot_token", "app_token")

HTTP_TIMEOUT_S: Final = 10.0


def factory(cfg: ChatAppConfig) -> SlackAdapter:
    files = cfg.platform.credential_files
    bot, app = (files[name].read_text(encoding="utf-8").strip() for name in REQUIRED_CREDENTIALS)
    client = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
    return SlackAdapter(WebApi(bot, app, client=client))

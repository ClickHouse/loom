"""The HTTP routes no op serves whose shapes are pinned like a pinned op's
(`server.operations.stable_contracts`): each with its contract number and the models of
what it reads and answers. A route's sides are `request` and `error`, which a client
sends or must parse to retry, and `response` and each `event:<name>` it streams."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from server.assistant.api.models_chat import (
    CHAT_EVENTS,
    ChatCompletionAnswer,
    ChatCompletionsRequest,
)
from server.auth.route_models import OAuthErrorBody, TokenExchangeAnswer, WhoamiAnswer

if TYPE_CHECKING:
    from pydantic import BaseModel


@dataclass(frozen=True)
class RouteContract:
    # The route as a client calls it, such as `/v1/whoami`.
    key: str
    contract: int
    request: type[BaseModel] | None = None
    response: type[BaseModel] | None = None
    # The requests whose answer `response` pins, when the route answers others in other
    # shapes; '' when it pins every answer.
    response_of: str = ""
    error: type[BaseModel] | None = None
    # The events a streaming route sends, by event name.
    events: Mapping[str, type[BaseModel]] = field(default_factory=dict)


ROUTE_CONTRACTS: tuple[RouteContract, ...] = (
    RouteContract("/v1/whoami", 1, response=WhoamiAnswer),
    # The token-exchange grant's answer, and the error body every grant answers.
    RouteContract(
        "/oauth/token",
        1,
        response=TokenExchangeAnswer,
        response_of="token-exchange grant",
        error=OAuthErrorBody,
    ),
    # The assistant's chat answer, whole or streamed. Its refusals answer the shared error
    # envelope, whose outcome rows `tests/unit/snapshots/assistant_contract.json` pins.
    RouteContract(
        "/v1/assistant/chat/completions",
        1,
        request=ChatCompletionsRequest,
        response=ChatCompletionAnswer,
        events=CHAT_EVENTS,
    ),
)


__all__ = ["ROUTE_CONTRACTS", "RouteContract"]

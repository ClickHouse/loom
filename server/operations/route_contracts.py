"""The HTTP routes no op serves whose shapes are pinned like a pinned op's
(`server.operations.stable_contracts`): each with its contract number and the models of
what it reads and answers. A route's sides are `request` and `error`, which a client
sends or must parse to retry, and `response` and each `event:<name>` it streams."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic import BaseModel


@dataclass(frozen=True)
class RouteContract:
    # The route as a client calls it, such as `/v1/whoami`.
    key: str
    contract: int
    request: type[BaseModel] | None = None
    response: type[BaseModel] | None = None
    error: type[BaseModel] | None = None
    # The events a streaming route sends, by event name.
    events: Mapping[str, type[BaseModel]] = field(default_factory=dict)


ROUTE_CONTRACTS: tuple[RouteContract, ...] = ()


__all__ = ["ROUTE_CONTRACTS", "RouteContract"]

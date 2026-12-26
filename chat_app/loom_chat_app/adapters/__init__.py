"""Platform adapters by name: the registered ones, and any package under this one.

A package adapter's module has `factory(cfg)`, which builds the adapter,
`REQUIRED_CREDENTIALS`, the names its `platform.credential_files` must hold,
`render(doc)`, which renders a document as the adapter posts it, with no credential and
no network call (`chat-app preview`), and `LIMITS`, what one message of the platform
takes.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from types import ModuleType
from typing import TYPE_CHECKING, cast

from loom_chat_app.adapters.base import Adapter
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

AdapterFactory = Callable[["ChatAppConfig"], Adapter]
Render = Callable[[ir.Document], ir.Payload]

_REGISTERED: dict[str, tuple[AdapterFactory, Render, Limits]] = {}


def register(name: str, factory: AdapterFactory, render: Render, limits: Limits) -> None:
    _REGISTERED[name] = (factory, render, limits)


def names() -> frozenset[str]:
    """The names the config accepts for `platform.adapter`."""
    packaged = {m.name for m in pkgutil.iter_modules(__path__) if m.ispkg}
    return frozenset(_REGISTERED) | packaged


def _package(name: str) -> ModuleType:
    return importlib.import_module(f"{__name__}.{name}")


def load(name: str) -> AdapterFactory:
    """A registered name's factory, else the `factory` of the package of that name."""
    if name in _REGISTERED:
        return _REGISTERED[name][0]
    return cast(AdapterFactory, _package(name).factory)


def renderer(name: str) -> Render:
    """A registered name's render, else the `render` of the package of that name."""
    if name in _REGISTERED:
        return _REGISTERED[name][1]
    return cast(Render, _package(name).render)


def limits(name: str) -> Limits:
    """What one message of the named platform takes."""
    if name in _REGISTERED:
        return _REGISTERED[name][2]
    return cast(Limits, _package(name).LIMITS)


def required_credentials(name: str) -> tuple[str, ...]:
    """The credential file names a package adapter needs; a registered one checks its own."""
    if name in _REGISTERED:
        return ()
    return cast(tuple[str, ...], _package(name).REQUIRED_CREDENTIALS)

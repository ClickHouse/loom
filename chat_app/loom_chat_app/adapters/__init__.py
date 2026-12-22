"""Platform adapters by name: the registered ones, and any package under this one.

A package adapter's module has `factory(cfg)`, which builds the adapter,
`REQUIRED_CREDENTIALS`, the names its `platform.credential_files` must hold, and
`render(doc)`, which renders a document as the adapter posts it, with no credential and
no network call (`chat-app preview`).
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from types import ModuleType
from typing import TYPE_CHECKING, cast

from loom_chat_app.adapters.base import Adapter
from loom_chat_app.renderer import ir

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

AdapterFactory = Callable[["ChatAppConfig"], Adapter]
Render = Callable[[ir.Document], ir.Payload]

_REGISTERED: dict[str, tuple[AdapterFactory, Render]] = {}


def register(name: str, factory: AdapterFactory, render: Render) -> None:
    _REGISTERED[name] = (factory, render)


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


def required_credentials(name: str) -> tuple[str, ...]:
    """The credential file names a package adapter needs; a registered one checks its own."""
    if name in _REGISTERED:
        return ()
    return cast(tuple[str, ...], _package(name).REQUIRED_CREDENTIALS)

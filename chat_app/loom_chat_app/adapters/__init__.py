"""Platform adapters by name: the registered ones, and any package under this one."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from loom_chat_app.adapters import testing
from loom_chat_app.adapters.base import Adapter

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

AdapterFactory = Callable[["ChatAppConfig"], Adapter]

_FACTORIES: dict[str, AdapterFactory] = {"testing": testing.factory}


def register(name: str, factory: AdapterFactory) -> None:
    _FACTORIES[name] = factory


def names() -> frozenset[str]:
    """The names the config accepts for `platform.adapter`."""
    packaged = {m.name for m in pkgutil.iter_modules(__path__) if m.ispkg}
    return frozenset(_FACTORIES) | packaged


def load(name: str) -> AdapterFactory:
    """A registered name's factory, else the `factory` of the package of that name."""
    if name in _FACTORIES:
        return _FACTORIES[name]
    module = importlib.import_module(f"{__name__}.{name}")
    return cast(AdapterFactory, module.factory)

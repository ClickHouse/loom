"""The example file of docs/guides/migrate-agent-framework.md, loaded as a module for the
unit tests that drive it on a scripted server and the integration tests that run it
against a real one."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

EXAMPLE = Path(__file__).resolve().parents[2] / "sdk/python/examples/migrate_agent_framework.py"


def load_example(name: str) -> ModuleType:
    """The example file as the module `name`, registered under it: a dataclass reads the
    module that defines it."""
    spec = importlib.util.spec_from_file_location(name, EXAMPLE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

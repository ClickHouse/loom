"""What the unit and the integration tests of `sdk/python/examples/knowledge_factory.py`
share: the loaded example and the form in which two result documents are compared."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

EXAMPLE = Path(__file__).resolve().parents[1] / "sdk/python/examples/knowledge_factory.py"

# The values that differ between two runs: ids, names, the address, hashes, versions,
# the revision a report was resolved with and waits. The hits of the review window are
# an observation of the ordinary legs, which depend on the embedder.
VOLATILE = frozenset(
    {
        "id",
        "marker",
        "base_url",
        "org",
        "team_namespace",
        "reporter_namespace",
        "namespace",
        "version",
        "sha256",
        "run_id",
        "report_id",
        "resolution_revision",
        "doc_id",
        "promotion_event",
        "promotion_events",
        "audit_request_id",
        "request_id",
        "waited_ms",
        "window_hits",
    }
)


def load_example(file_name: str = EXAMPLE.name) -> ModuleType:
    """The module `file_name` beside the entry, by default the entry, under a name of its
    own. It stays in `sys.modules`: a dataclass resolves its annotations through it."""
    path = EXAMPLE.parent / file_name
    spec = importlib.util.spec_from_file_location(f"{path.stem}_example", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def comparable(value: Any) -> Any:
    """`value` with every volatile value replaced by its field name, and without the
    request ids of a stage, whose count grows with every repeated read. An empty value
    stays empty, so a check that carries no request id is told from one that does."""
    if isinstance(value, list):
        return [comparable(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for name, item in value.items():
        if name == "request_ids":
            continue
        if name in VOLATILE and item not in ("", None):
            counted = name == "promotion_events"
            out[name] = [f"<{name}>" for _ in item] if counted else f"<{name}>"
        else:
            out[name] = comparable(item)
    return out

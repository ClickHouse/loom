"""The build hook that puts the SCIP converter in the SDK's wheel and sdist: the files
`loom.scip` runs, from the repository's `scripts/scip_harness`, under
`loom/_scip_harness/`. A wheel built from the sdist takes them from there. A copy of this
directory alone builds without them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

# scip_to_delta.py and what it imports for the indexers `loom.scip` names.
FILES = (
    "scip_to_delta.py",
    "scip_cpp_sites.py",
    "scip_sites.py",
    "scip_ts_paths.py",
    "utf8_paths.py",
    "vendor/scip_pb2.py",
    "vendor/README.md",
)


class ScipConverter(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        harness = Path(self.root).parent.parent / "scripts" / "scip_harness"
        if version == "editable" or not harness.is_dir():
            return
        for name in FILES:
            build_data["force_include"][str(harness / name)] = f"loom/_scip_harness/{name}"

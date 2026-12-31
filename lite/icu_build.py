"""Bundle the word-break dictionaries missing from embedded chDB on some platforms."""

from __future__ import annotations

import hashlib
import io
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

# ICU 78, as in chdb-core 26.12.0 and icu4py. All Lite platforms are little-endian.
URL = "https://github.com/unicode-org/icu/releases/download/release-78.3/icu4c-78.3-data-bin-l.zip"
SHA256 = "982619632b78887f1895b063e96e8c3cc7f99283337c8abbd05aa71635de613c"


def stage(directory: Path) -> None:
    with urllib.request.urlopen(URL, timeout=90) as response:
        archive = response.read()
    if hashlib.sha256(archive).hexdigest() != SHA256:
        raise ValueError("ICU data archive failed its SHA-256 check")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        for name in ("icudt78l.dat", "LICENSE"):
            (directory / name).write_bytes(bundle.read(name))


class IcuData(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        self.staging = tempfile.TemporaryDirectory()
        stage(Path(self.staging.name))
        build_data["force_include"][self.staging.name] = "loom_lite_icu"

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        self.staging.cleanup()

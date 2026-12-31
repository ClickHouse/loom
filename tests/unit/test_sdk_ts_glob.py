"""The TypeScript SDK locks glob to a release that checks ignored directories on literal paths."""

import json
from pathlib import Path

SDK = Path(__file__).resolve().parents[2] / "sdk" / "typescript"


def test_every_locked_glob_uses_the_patched_override() -> None:
    override = json.loads((SDK / "package.json").read_text())["overrides"]["glob"]
    packages = json.loads((SDK / "package-lock.json").read_text())["packages"]
    versions = {
        package["version"]
        for path, package in packages.items()
        if path.endswith("node_modules/glob")
    }
    assert versions == {override}
    assert tuple(map(int, override.split("."))) >= (15, 0, 14)

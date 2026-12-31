"""The ADK 2.7 compatibility check uses the same glob release throughout its lockfile."""

import json
from pathlib import Path

from packaging.version import Version

FIXTURE = Path(__file__).resolve().parents[2] / ".github/google-adk-2.7"


def test_adk_glob_override_covers_every_locked_copy() -> None:
    package = json.loads((FIXTURE / "package.json").read_text())
    lock = json.loads((FIXTURE / "package-lock.json").read_text())
    pin = package["overrides"]["glob"]
    assert Version(pin) >= Version("15.0.14")
    assert {
        entry["version"]
        for path, entry in lock["packages"].items()
        if path.endswith("node_modules/glob")
    } == {pin}

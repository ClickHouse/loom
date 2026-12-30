"""The settings package imports without the ClickHouse driver.

The software factory's host environment installs only its harbor requirements, and it
reads the model roles from the settings catalog to pin them for a study
(`examples/software_factory/harbor/provision.py`). Importing the package builds
`Settings`, which runs every field validator, so a validator that imports a module
needing `clickhouse_connect` breaks that host.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_settings_import_without_the_clickhouse_driver() -> None:
    code = "import sys; sys.modules['clickhouse_connect'] = None\nimport server.settings\n"
    run = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert run.returncode == 0, run.stderr

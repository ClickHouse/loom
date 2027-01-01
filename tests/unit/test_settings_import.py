"""The settings package imports without the ClickHouse driver.

The software factory's host environment installs only its harbor requirements, and it
reads the model roles from the settings catalog to pin them for a study
(`examples/software_factory/harbor/provision.py`). Importing the package builds
`Settings`, which runs every field validator, so a validator that imports a module
needing `clickhouse_connect` breaks that host.
"""

from __future__ import annotations

import sys
from pathlib import Path

from tests._inner_run import run_inner

ROOT = Path(__file__).resolve().parents[2]


def test_settings_import_without_the_clickhouse_driver() -> None:
    code = "import sys; sys.modules['clickhouse_connect'] = None\nimport server.settings\n"
    run = run_inner([sys.executable, "-c", code], cwd=ROOT)
    assert run.returncode == 0, run.stderr

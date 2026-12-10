"""The cell overlay: git mirrors on the workers pods only, the cell's settings, and the
refusals beside `workers.keepsMirrors` (`scripts/gates/helm_cell_values.py`)."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from scripts.gates import helm_cell_values
from server.settings import Settings
from server.settings._file import read_settings_file

pytestmark = pytest.mark.skipif(
    not shutil.which("helm"), reason="needs helm (the CI helm job runs it)"
)


def test_only_the_workers_pods_keep_git_mirrors_on_a_cell() -> None:
    helm_cell_values.main()


def test_the_cell_settings_file_loads_without_an_unknown_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text(helm_cell_values.cell_settings_file())
    with caplog.at_level(logging.WARNING, logger="server.settings._file"):
        values = read_settings_file(str(path), set(Settings.model_fields))
    assert not caplog.records, caplog.text
    assert values["self_signup"] == "off" and values["self_signup_new_org"] is False
    Settings.model_validate(values)

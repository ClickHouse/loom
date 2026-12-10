"""The cell overlay: git mirrors cloned on the workers pods only, the cell's settings, and
the refusals beside `cache.cloneMirrors` (`scripts/gates/helm_cell_values.py`)."""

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


def test_the_cell_values_gate_passes() -> None:
    helm_cell_values.main()


@pytest.mark.parametrize("overlays", [helm_cell_values.CELL, helm_cell_values.CLICKHOUSE_ONLY_CELL])
def test_the_cell_settings_file_loads_without_an_unknown_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, overlays: tuple[str, ...]
) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text(helm_cell_values.cell_settings_file(overlays))
    with caplog.at_level(logging.WARNING, logger="server.settings._file"):
        values = read_settings_file(str(path), set(Settings.model_fields))
    assert not caplog.records, caplog.text
    assert values["self_signup"] == "off" and values["self_signup_new_org"] is False
    Settings.model_validate(values)


def test_a_cell_that_names_no_bucket_refuses_to_start(tmp_path: Path) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text(helm_cell_values.cell_settings_file(bucket=""))
    values = read_settings_file(str(path), set(Settings.model_fields))
    with pytest.raises(ValueError, match="needs LOOM_DOCUMENT_S3_BUCKET"):
        Settings.model_validate(values)


@pytest.mark.parametrize(
    ("overlays", "postgres"),
    [(helm_cell_values.CELL, True), (helm_cell_values.CLICKHOUSE_ONLY_CELL, False)],
    ids=["postgres cell", "clickhouse-only cell"],
)
def test_only_a_postgres_cell_requires_codes_and_holds_codes_first_off(
    tmp_path: Path, overlays: tuple[str, ...], postgres: bool
) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text(helm_cell_values.cell_settings_file(overlays))
    loaded = Settings.model_validate(read_settings_file(str(path), set(Settings.model_fields)))
    assert loaded.vector_codec_required is postgres
    assert loaded.vector_search_quantized_codes is not postgres
    assert loaded.namespace_scan_ceiling_rows == (25_000 if postgres else 1_000_000)

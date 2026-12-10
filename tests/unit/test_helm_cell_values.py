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


@pytest.mark.parametrize(
    "overlays",
    [helm_cell_values.CELL, helm_cell_values.CLICKHOUSE_ONLY_CELL],
    ids=["postgres cell", "clickhouse-only cell"],
)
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
    "overlays",
    [helm_cell_values.CELL, helm_cell_values.CLICKHOUSE_ONLY_CELL],
    ids=["postgres cell", "clickhouse-only cell"],
)
def test_a_cell_requires_codes_and_holds_codes_first_off_in_both_modes(
    tmp_path: Path, overlays: tuple[str, ...]
) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text(helm_cell_values.cell_settings_file(overlays))
    loaded = Settings.model_validate(read_settings_file(str(path), set(Settings.model_fields)))
    assert loaded.vector_codec_required is True
    assert loaded.vector_search_quantized_codes is False
    assert loaded.namespace_scan_ceiling_rows == 25_000


@pytest.mark.parametrize(
    ("overlays", "authority", "runs"),
    [
        (helm_cell_values.CELL, "postgres", True),
        (helm_cell_values.CLICKHOUSE_ONLY_CELL, "clickhouse", False),
    ],
    ids=["postgres cell", "clickhouse-only cell"],
)
def test_the_overlay_clears_payloads_only_where_postgres_holds_the_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overlays: tuple[str, ...],
    authority: str,
    runs: bool,
) -> None:
    """Both modes take the overlay's switch; a ClickHouse-only cell has no journal to
    clear, so it starts no clearing loop."""
    from server.settings import settings
    from server.workers import registry

    path = tmp_path / "loom.yaml"
    path.write_text(helm_cell_values.cell_settings_file(overlays))
    loaded = Settings.model_validate(read_settings_file(str(path), set(Settings.model_fields)))
    assert loaded.pg_payload_clear_enabled is True
    assert loaded.ch_backup_interval_minutes == 1440
    assert loaded.pg_payload_restore_horizon_minutes == 0
    monkeypatch.setattr(settings, "pg_payload_clear_enabled", True)
    monkeypatch.setattr(settings, "storage_authority", authority)
    assert ("pg_payload_clear" in registry.enabled_worker_names()) is runs

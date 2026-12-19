"""The single tracker org setting is gone: each tracker namespace names its org. A
deployment that still sets the old variable or file key boots, with the name logged as
one this build does not read, and nothing in the code, tests or docs reads it, except
the upgrade guide that says to remove it."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from server.settings import Settings, unknown_env_keys
from server.settings._file import read_settings_file

ROOT = Path(__file__).resolve().parents[2]
# Spelled in two parts so this file is not a hit of its own search
_FIELD = "tracker" + "_org"
_ENV = "LOOM_" + _FIELD.upper()
# Where the removed name is still said: the steps that remove it
_SAYS_TO_REMOVE = {"docs/operations/upgrades.md", "docs/architecture/rolling-upgrades.md"}


def test_settings_have_no_tracker_org() -> None:
    assert _FIELD not in Settings.model_fields


def test_the_old_variable_is_logged_as_unknown_and_ignored(monkeypatch) -> None:
    monkeypatch.setenv(_ENV, "acme")
    assert _ENV in unknown_env_keys(Settings.model_fields, None)
    assert not hasattr(Settings(_env_file=None), _FIELD)


def test_the_old_file_key_is_logged_and_ignored(tmp_path: Path, caplog) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(f"version: 1\nsettings:\n  {_FIELD}: acme\n  code_org: acme\n")
    with caplog.at_level(logging.WARNING):
        values = read_settings_file(str(path), set(Settings.model_fields))
    assert values == {"code_org": "acme"}
    assert f"no setting is named {_FIELD}; ignored" in caplog.text


@pytest.mark.parametrize("name", [_FIELD, _ENV])
def test_nothing_reads_or_documents_the_old_name(name: str) -> None:
    found = subprocess.run(
        ["git", "grep", "-l", "-w", name, "--", "server", "tests", "deploy", "docs", "sdk"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode in (0, 1), found.stderr
    hits = set(found.stdout.split()) - _SAYS_TO_REMOVE
    assert hits == set(), f"{name} is still named in {sorted(hits)}"

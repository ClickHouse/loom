"""LOOM_SELF_SIGNUP_ORG refuses `-` and `*` (cell.ORG_FREE) and reads a blank value as unset."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from server.core import cell
from server.settings import Settings
from server.settings._file import SettingsFileError


@pytest.fixture(autouse=True)
def _no_outside_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_SELF_SIGNUP_ORG", raising=False)
    monkeypatch.delenv("LOOM_SETTINGS_FILE", raising=False)


# The catalog spells the set itself, since `cell` imports the settings: these cases hold
# the two together, blank being the one that reads as unset.
@pytest.mark.parametrize("value", [*sorted(cell.ORG_FREE - {""}), " * ", "- "])
def test_a_name_that_names_no_org_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("LOOM_SELF_SIGNUP_ORG", value)
    with pytest.raises(ValidationError, match="LOOM_SELF_SIGNUP_ORG"):
        Settings(_env_file=None)


# Shadowed by the environment too, so removing the variable later cannot stop a start.
@pytest.mark.parametrize("env", [None, "acme"])
def test_the_settings_file_is_checked_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str | None
) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text("version: 1\nsettings:\n  self_signup_org: '*'\n", encoding="utf-8")
    monkeypatch.setenv("LOOM_SETTINGS_FILE", str(path))
    if env is not None:
        monkeypatch.setenv("LOOM_SELF_SIGNUP_ORG", env)
    with pytest.raises(SettingsFileError, match="self_signup_org .*LOOM_SELF_SIGNUP_ORG"):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["", " "])
def test_a_blank_value_takes_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    # As `loom up` and install.sh read it, and as LOOM_DEFAULT_NAMESPACE does.
    monkeypatch.setenv("LOOM_SELF_SIGNUP_ORG", value)
    assert Settings(_env_file=None).self_signup_org == "dev"


@pytest.mark.parametrize("value", ["acme", " acme"])
def test_an_org_name_loads_as_written(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("LOOM_SELF_SIGNUP_ORG", value)
    assert Settings(_env_file=None).self_signup_org == value

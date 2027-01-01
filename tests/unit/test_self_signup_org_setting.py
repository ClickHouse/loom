"""LOOM_SELF_SIGNUP_ORG names an org. Sign-ups, a call without a token with sign-in off
and a `*` token with no org land in it, and no org check admits anyone in an org that
names no tenant (`cell.ORG_FREE`), so such a value stops the load in both modes."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from server.core import cell
from server.settings import Settings


@pytest.fixture(autouse=True)
def _no_outside_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_SELF_SIGNUP_ORG", raising=False)
    monkeypatch.delenv("LOOM_SETTINGS_FILE", raising=False)


# The catalog spells the set itself, since `cell` imports the settings: these cases hold
# the two together.
@pytest.mark.parametrize("value", [*sorted(cell.ORG_FREE), " ", " * "])
def test_a_name_that_names_no_org_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("LOOM_SELF_SIGNUP_ORG", value)
    with pytest.raises(ValidationError, match="LOOM_SELF_SIGNUP_ORG"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_settings_file_is_checked_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "loom.yaml"
    path.write_text("version: 1\nsettings:\n  self_signup_org: '*'\n", encoding="utf-8")
    monkeypatch.setenv("LOOM_SETTINGS_FILE", str(path))
    with pytest.raises(ValidationError, match="LOOM_SELF_SIGNUP_ORG"):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["acme", " acme"])
def test_an_org_name_loads_as_written(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    # Not stripped: a deployment whose org name carries a space keeps its org.
    monkeypatch.setenv("LOOM_SELF_SIGNUP_ORG", value)
    assert Settings(_env_file=None).self_signup_org == value  # type: ignore[call-arg]


def test_the_default_is_dev() -> None:
    assert Settings(_env_file=None).self_signup_org == "dev"  # type: ignore[call-arg]

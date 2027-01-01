"""The release workflow pins one published wheel without changing the install or test."""

from __future__ import annotations

import pytest

from scripts.release import homebrew

FORMULA = homebrew.FORMULA.read_text()
VERSION = "123.10.0"
NAME = f"clickhouse_loom_lite-{VERSION}-py3-none-any.whl"
URL = f"https://files.pythonhosted.org/packages/ab/cd/{'e' * 60}/{NAME}"
DIGEST = "f" * 64
WHEEL = {"filename": NAME, "url": URL, "digests": {"sha256": DIGEST}, "yanked": False}


def test_the_published_wheel_and_checksum_move_together() -> None:
    updated = homebrew.update(FORMULA, VERSION, [{"filename": "other.whl"}, WHEEL])
    assert f'url "{URL}", using: :nounzip' in updated
    assert f'sha256 "{DIGEST}"' in updated
    assert homebrew.PIN.sub("", updated) == homebrew.PIN.sub("", FORMULA)
    for version in (VERSION, "123.9.9"):
        assert homebrew.update(updated, version, []) == updated


@pytest.mark.parametrize(
    "change",
    [
        {"yanked": True},
        {"filename": "other.whl"},
        {"url": URL + ".zip"},
        {"url": URL.replace("files.pythonhosted.org", "example.org")},
        {"digests": {"sha256": "invalid"}},
    ],
)
def test_an_unusable_wheel_stops_the_bump(change: dict) -> None:
    with pytest.raises(ValueError):
        homebrew.update(FORMULA, VERSION, [WHEEL | change])


def test_a_candidate_cannot_replace_the_final() -> None:
    with pytest.raises(ValueError, match="final release"):
        homebrew.update(FORMULA, "123.10.0-rc.1", [WHEEL])

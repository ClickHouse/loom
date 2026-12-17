"""The autouse fixture that puts the store's process-wide seams back (`tests/conftest.py`)
covers a module a test first imports while it runs: the registry version this process last
reported is not left for the tests after it."""

from __future__ import annotations

import pytest

from tests.unit.conftest import _REPO

pytest_plugins = ["pytester"]

_INNER_INI = """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
asyncio_default_test_loop_scope = session
"""
_TESTS = """
import sys

NAME = "server.code.app.index.store_control.keeper.snapshot"


def test_a_imports_the_registry_and_reports_a_version():
    assert NAME not in sys.modules
    import server.code.app.index.store_control.keeper.snapshot as registry

    registry._REPORTED = ("leaked", 1)


def test_b_meets_the_registry_as_a_process_starts_it():
    assert sys.modules[NAME]._REPORTED is None
"""


def test_a_registry_first_imported_by_a_test_is_put_back(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeini(_INNER_INI)
    pytester.makeconftest("from tests.conftest import _store_seams_left_as_found  # noqa: F401\n")
    pytester.makepyfile(test_inner=_TESTS)
    result = pytester.runpytest_subprocess("-p", "no:randomly", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)

"""The app a case imports after the transport stand-ins replaced the op list serves the
registry's ops: `tests/unit/nesting_transports.py` imports it when it is collected."""

from __future__ import annotations

import pytest

from tests.unit.conftest import _REPO

pytest_plugins = ["pytester"]

# The unit conftest removes the developer's environment before the settings load.
_INNER_CONFTEST = """
import tests.unit.conftest  # noqa: F401
"""
# The first case imports `server.main` while the op list is the probe's; the second reads
# the app the process keeps.
_INNER_TESTS = """
from pydantic import BaseModel

from tests.unit.nesting_transports import probe, wire


class _In(BaseModel):
    pass


class _Out(BaseModel):
    pass


async def _run(_inp):
    return _Out()


def test_a_case_imports_the_app_after_the_stand_ins_replaced_the_op_list(monkeypatch):
    wire(monkeypatch, [probe("test.wired", _In, _Out, _run, writes=False)])
    from server import main  # noqa: F401


def test_the_app_serves_the_registrys_ops():
    from server import main

    assert main.app.url_path_for("memory.search") == "/v1/memory.search"
"""


def test_the_app_imported_after_the_stand_ins_serves_the_registrys_ops(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the helper no longer imports the app at collection: the app is then
    built from the probe ops of the first case that imports it, and every later case of
    the process that posts a registry op to it gets a 404."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(_INNER_CONFTEST)
    pytester.makepyfile(test_inner=_INNER_TESTS)
    result = pytester.runpytest_subprocess("-p", "no:randomly", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)

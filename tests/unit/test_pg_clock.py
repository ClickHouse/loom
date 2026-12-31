"""pg_clock drives the test's loop, refuses a test off the function loop and a plain
function under its mark, and fails a test that leaves a task behind. The guard it shares
with the other fixtures that drive a case's own loop (`needs_function_loop`) fails a case
in the name of the fixture that calls it, and so does the guard of a fixture that drives
the session loop (`needs_session_loop`). Each fixture that calls one of the two is read
for its call."""

from __future__ import annotations

import ast

import pytest

from tests._inner_run import INNER_TIMEOUT_S
from tests.unit.conftest import _REPO

pytest_plugins = ["pytester"]

_INNER_INI = """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
asyncio_default_test_loop_scope = session
"""
_INNER_TESTS = """
import asyncio

import pytest

# Held here: the loop keeps only weak references to tasks.
_LEFT = []


@pytest.mark.asyncio(loop_scope="function")
async def test_waiting_one_second_moves_the_clock_one_second(pg_clock):
    from server.cli import cell_control
    from server.core import pg
    from server.core.schema import pg_migrate
    from server.insights.app import provider_barrier

    start = pg_clock()
    await asyncio.sleep(1)
    now = start + 1
    assert start > 0 and asyncio.get_running_loop().time() == pg_clock() == now
    assert pg.time.monotonic() == pg_migrate.time.monotonic() == now
    assert cell_control.time.monotonic() == provider_barrier.monotonic() == now


async def test_on_the_session_loop(pg_clock):
    pass


@pytest.mark.asyncio(loop_scope="function")
def test_a_plain_function_under_the_mark(pg_clock):
    pass


@pytest.mark.asyncio(loop_scope="function")
async def test_leaves_a_task(pg_clock):
    _LEFT.append(asyncio.get_running_loop().create_task(asyncio.Event().wait()))
"""


def test_pg_clock_drives_the_loop_and_refuses_misuse(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeini(_INNER_INI)
    pytester.makeconftest("from tests.unit.conftest import pg_clock  # noqa: F401\n")
    pytester.makepyfile(test_inner=_INNER_TESTS)
    result = pytester.runpytest_subprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", timeout=INNER_TIMEOUT_S
    )
    # A conftest that fails at import ends the run with no summary line for the outcomes.
    assert result.ret != pytest.ExitCode.USAGE_ERROR, result.stderr.str()
    # The leaking test passes its call and errors at teardown.
    result.assert_outcomes(passed=2, errors=3)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at setup of test_on_the_session_loop*",
            "*pg_clock needs pytest.mark.asyncio(loop_scope='function')*",
            "*ERROR at setup of test_a_plain_function_under_the_mark*",
            "*pg_clock needs an async test function, not a plain one under the mark*",
            "*ERROR at teardown of test_leaves_a_task*",
            "*the test left tasks on its loop*",
        ]
    )


# The guard alone, in a fresh process, as the one line of a fixture a case asks for and of an
# autouse fixture, which reaches every case of its file: the guard refuses a plain function
# with no mark too, so an autouse fixture of a file that holds one returns before the guard.
_GUARD_CONFTEST = """
import pytest
import pytest_asyncio

from tests.unit.clock_fake import needs_function_loop


@pytest_asyncio.fixture({autouse}loop_scope="function")
async def {name}(request):
    needs_function_loop(request)
    yield
"""
# An autouse fixture that asks for the guarded one by name, as a fixture does that gives the
# clock to some cases of its file: the guard names the fixture it is the first line of.
_ASKS_BY_NAME = """

@pytest.fixture(autouse=True)
def _asks_for_the_clock(request):
    request.getfixturevalue("a_clock")
"""
_GUARD_TESTS = """
import pytest


@pytest.mark.asyncio(loop_scope="function")
async def test_on_a_function_loop({asked}):
    pass


async def test_on_the_session_loop({asked}):
    pass


@pytest.mark.asyncio(loop_scope="function")
def test_a_plain_function_under_the_mark({asked}):
    pass


def test_a_plain_function({asked}):
    pass
"""


@pytest.mark.parametrize(
    ("name", "reached"),
    [("a_clock", "asked_for"), ("_a_clock_of_every_case", "autouse"), ("a_clock", "by_name")],
    ids=["asked_for", "autouse", "asked_for_by_name"],
)
def test_the_guard_refuses_every_case_off_the_function_loop_in_its_fixtures_name(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, name: str, reached: str
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeini(_INNER_INI)
    conftest = _GUARD_CONFTEST.format(
        name=name, autouse="autouse=True, " if reached == "autouse" else ""
    )
    pytester.makeconftest(conftest + (_ASKS_BY_NAME if reached == "by_name" else ""))
    pytester.makepyfile(
        test_inner=_GUARD_TESTS.format(asked=name if reached == "asked_for" else "")
    )
    result = pytester.runpytest_subprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", timeout=INNER_TIMEOUT_S
    )
    # A conftest that fails at import ends the run with no summary line for the outcomes.
    assert result.ret != pytest.ExitCode.USAGE_ERROR, result.stderr.str()
    result.assert_outcomes(passed=1, errors=3)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at setup of test_on_the_session_loop*",
            f"*{name} needs pytest.mark.asyncio(loop_scope='function')*",
            "*ERROR at setup of test_a_plain_function_under_the_mark*",
            f"*{name} needs an async test function, not a plain one under the mark*",
            "*ERROR at setup of test_a_plain_function*",
            f"*{name} needs pytest.mark.asyncio(loop_scope='function')*",
        ]
    )


# The guard of a fixture on the session loop, alone, in a fresh process. The fixture carries
# no `loop_scope`, as the fixtures that call the guard are declared.
_SESSION_GUARD_CONFTEST = """
import pytest

from tests.unit.clock_fake import needs_session_loop


@pytest.fixture
async def a_clock(request):
    needs_session_loop(request)
    yield
"""
_SESSION_GUARD_TESTS = """
import pytest


async def test_on_the_session_loop(a_clock):
    pass


@pytest.mark.asyncio
async def test_under_a_bare_mark(a_clock):
    pass


@pytest.mark.asyncio(loop_scope="function")
async def test_on_a_function_loop(a_clock):
    pass


def test_a_plain_function(a_clock):
    pass
"""


def test_the_session_guard_refuses_every_case_off_the_session_loop_in_its_fixtures_name(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeini(_INNER_INI)
    pytester.makeconftest(_SESSION_GUARD_CONFTEST)
    pytester.makepyfile(test_inner=_SESSION_GUARD_TESTS)
    result = pytester.runpytest_subprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", timeout=INNER_TIMEOUT_S
    )
    # A conftest that fails at import ends the run with no summary line for the outcomes.
    assert result.ret != pytest.ExitCode.USAGE_ERROR, result.stderr.str()
    result.assert_outcomes(passed=2, errors=2)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at setup of test_on_a_function_loop*",
            "*a_clock needs the session loop, not loop_scope='function'*",
            "*ERROR at setup of test_a_plain_function*",
            "*a_clock needs an async test function, not a plain one*",
        ]
    )


# The fixtures that run a loop on a manual clock, each with the guard its body calls.
_GUARDED = [
    ("conftest.py", "pg_clock", "needs_function_loop"),
    ("test_cell_attach.py", "_trigger_try_clock", "needs_function_loop"),
    ("test_cell_place_http_deadline.py", "exchange", "needs_function_loop"),
    ("test_cell_retirement.py", "_request_clock", "needs_function_loop"),
    ("test_client_metadata.py", "idle_clock", "needs_function_loop"),
    ("test_code_graph_stats_pass_budget.py", "_pass_deadline_clock", "needs_function_loop"),
    ("test_directory_control_cleanup.py", "_control_clock", "needs_function_loop"),
    ("test_live_source_search.py", "idle_clock", "needs_function_loop"),
    ("test_restore_unsupersede.py", "_key_locks", "needs_function_loop"),
    ("test_source_repo_search.py", "renewal_clock", "needs_function_loop"),
    ("test_erasure_mutation_wait.py", "_mutation_clock", "needs_session_loop"),
    ("test_lease_writes.py", "idle_loop", "needs_session_loop"),
    ("test_mirror_latch_shared.py", "clock", "needs_session_loop"),
    ("test_names_replaced.py", "idle_loop", "needs_session_loop"),
    ("test_org_deletion.py", "clock", "needs_session_loop"),
]


@pytest.mark.parametrize(
    ("file", "fixture", "guard"), _GUARDED, ids=[f"{row[0]}::{row[1]}" for row in _GUARDED]
)
def test_a_fixture_that_runs_a_loop_on_a_manual_clock_calls_its_guard(
    file: str, fixture: str, guard: str
) -> None:
    """Fails when the fixture drops its guard: a case off the fixture's loop then reads a
    clock that never moves, where the guard fails it at setup."""
    tree = ast.parse((_REPO / "tests" / "unit" / file).read_text(encoding="utf-8"))
    [found] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == fixture
    ]
    assert f"{guard}(request)" in [ast.unparse(statement) for statement in found.body]

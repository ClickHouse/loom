"""The unit conftest finds a source module first imported while a test patched a name
it binds at import, and drops it after that test, so no later test sees the double.

The cases that need a fresh process for another conftest guard are here too.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from unittest.mock import MagicMock, create_autospec

import pytest

from server.code.store.index import CodeRepo
from server.core.ch import get_client
from tests._inner_run import INNER_TIMEOUT_S
from tests.unit.conftest import _REPO, _double_bound_at_import, _source_modules_since

pytest_plugins = ["pytester"]

_PROBE = "server._import_binding_probe"


@pytest.fixture
def probe() -> Iterator[types.ModuleType]:
    module = types.ModuleType(_PROBE)
    module.__file__ = str(_REPO / "server" / "_import_binding_probe.py")
    yield module
    sys.modules.pop(_PROBE, None)


def _fake_first_import(module: types.ModuleType, **names: object) -> set[str]:
    """Put `module` in `sys.modules` holding `names`, as a first import would."""
    before = set(sys.modules)
    vars(module).update(names)
    sys.modules[_PROBE] = module
    return before


def test_a_mock_bound_at_first_import_is_found(probe) -> None:
    before = _fake_first_import(probe, CodeRepo=MagicMock(return_value=object()))
    assert _double_bound_at_import(before)


def test_a_lambda_the_test_defined_is_found(probe) -> None:
    before = _fake_first_import(probe, CodeRepo=lambda: object())
    assert _double_bound_at_import(before)


def test_an_autospecced_function_is_found(probe) -> None:
    before = _fake_first_import(probe, get_client=create_autospec(get_client))
    assert _double_bound_at_import(before)


class _FakeRepo:
    pass


def test_an_instance_of_a_test_class_is_found(probe) -> None:
    before = _fake_first_import(probe, CodeRepo=_FakeRepo())
    assert _double_bound_at_import(before)


def test_a_class_the_test_defined_is_found(probe) -> None:
    before = _fake_first_import(probe, CodeRepo=_FakeRepo)
    assert _double_bound_at_import(before)


@pytest.mark.parametrize(
    "where", ["tests/_probe.py", ".venv/lib/site-packages/_probe.py", "../elsewhere/_probe.py"]
)
def test_a_module_outside_the_source_files_is_not_checked(probe, where: str) -> None:
    probe.__file__ = str(_REPO / where)
    before = _fake_first_import(probe, CodeRepo=MagicMock())
    assert not _double_bound_at_import(before)


def test_the_drop_set_includes_tests_helpers(probe) -> None:
    probe.__file__ = str(_REPO / "tests" / "unit" / "_probe_helper.py")
    before = _fake_first_import(probe)
    assert _source_modules_since(before, tests=True) == [_PROBE]


def test_a_scripts_module_is_checked(probe) -> None:
    probe.__file__ = str(_REPO / "scripts" / "_probe.py")
    before = _fake_first_import(probe, CodeRepo=MagicMock())
    assert _double_bound_at_import(before)


def test_a_namespace_holding_a_mock_attribute_is_not_found(probe) -> None:
    before = _fake_first_import(probe, settings=types.SimpleNamespace(mock=MagicMock()))
    assert not _double_bound_at_import(before)


def test_the_real_class_is_not_found(probe) -> None:
    before = _fake_first_import(probe, CodeRepo=CodeRepo)
    assert not _double_bound_at_import(before)


def test_a_blocked_import_is_skipped() -> None:
    before = set(sys.modules)
    sys.modules[_PROBE] = None  # type: ignore[assignment]
    try:
        assert not _double_bound_at_import(before)
    finally:
        sys.modules.pop(_PROBE, None)


def test_a_module_imported_before_the_test_is_not_checked(probe) -> None:
    before = _fake_first_import(probe, CodeRepo=MagicMock()) | {_PROBE}
    assert not _double_bound_at_import(before)


def _inner_run(pytester: pytest.Pytester) -> pytest.RunResult:
    """The inner files in a fresh pytest process. A conftest that fails at import ends that
    run with no summary line for the outcomes, so its traceback is the failure text here."""
    result = pytester.runpytest_subprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", timeout=INNER_TIMEOUT_S
    )
    assert result.ret != pytest.ExitCode.USAGE_ERROR, result.stderr.str()
    return result


# The fixture itself, in a fresh process: scip_delta binds CodeRepo when first imported,
# and scip_full holds scip_delta's apply_delta, which reads CodeRepo from scip_delta's
# globals, so scip_full must go too; both were first imported in the leaking test, and
# the fixture drops every such module.
_INNER_CONFTEST = """
import server.code.app.index  # noqa: F401 (the package is loaded before the tests)
from tests.unit.conftest import _test_double_bound_at_import_dropped  # noqa: F401
"""
_INNER_TESTS = """
import sys
from unittest.mock import patch


def test_first_import_under_a_patch():
    with patch("server.code.store.index.CodeRepo", lambda: None):
        import server.code.app.index.scip_full  # noqa: F401
        import tests.unit.clock_fake  # noqa: F401 (a tests/ helper first imported here)


def test_a_patch_on_the_module_itself(monkeypatch):
    # Runs after the test above: the fixture dropped every module that test first imported
    # (scip_delta, scip_full, the clock_fake helper) and the package's attribute for each,
    # so `from package import` runs them again and they bind the real class. The patch
    # below is undone before the fixture looks.
    assert "server.code.app.index.scip_delta" not in sys.modules
    assert "server.code.app.index.scip_full" not in sys.modules
    assert "tests.unit.clock_fake" not in sys.modules
    from server.code.app.index import scip_delta as sd
    from server.code.app.index import scip_full as full
    import server.code.store.index as index

    assert sd.CodeRepo is index.CodeRepo
    assert full.apply_delta.__globals__["CodeRepo"] is index.CodeRepo
    monkeypatch.setattr(sd, "CodeRepo", lambda: None)


def test_the_patched_module_is_kept():
    # The monkeypatch above was undone before the fixture looked, so nothing was dropped.
    assert "server.code.app.index.scip_delta" in sys.modules
"""


def test_a_module_imported_under_a_patch_is_imported_again_with_the_real_names(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(_INNER_CONFTEST)
    pytester.makepyfile(test_inner=_INNER_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=3)


# `_op_registry_imported` of tests/conftest.py, in a fresh process whose one test file imports
# no registry, as in a run of a few files. A module-scoped fixture is set up after every
# session-scoped one and before the first function-scoped one, where
# `_test_double_bound_at_import_dropped` takes its snapshot: the registry it finds was
# imported outside every test's window.
#
# `_platform_seams_wired` runs here under a name that sorts before the import's. pytest sets
# up the autouse fixtures of one scope in the order of their names, so in this process only
# the fixture's own request for the import puts the import first, and the wiring it calls
# fails the run when the registry is not held yet.
#
# That check shows the request only where no import of the inner conftest loads the registry
# and pytest lists the wiring before the import, and it runs only where the fixture reads
# `wire` from `server.wiring` at its call. The inner conftest asserts the first after its
# imports. The inner test asserts the rest: the place of the wiring and the import in its
# request's fixture names, and the mark the wrapper leaves when it runs.
_REGISTRY_CONFTEST = """
import sys

import server.wiring
from tests.conftest import _op_registry_imported  # noqa: F401
from tests.conftest import _platform_seams_wired as _a_seams_wired  # noqa: F401

# An import above that loads the registry makes the wrapper's check below pass without the
# wiring fixture's request for the import.
assert "server.operations.registry" not in sys.modules, "an import above loads the op registry"

_wire = server.wiring.wire


def _wire_after_the_registry():
    assert "server.operations.registry" in sys.modules, "wired before the op registry"
    _wire_after_the_registry.ran = True
    _wire()


_wire_after_the_registry.ran = False
server.wiring.wire = _wire_after_the_registry
"""
_REGISTRY_TESTS = """
import sys

import pytest

import server.wiring


@pytest.fixture(scope="module")
def registry_held():
    return "server.operations.registry" in sys.modules


def test_the_registry_is_held_before_the_first_function_scoped_fixture(request, registry_held):
    assert registry_held
    names = request.fixturenames
    assert names.index("_a_seams_wired") < names.index("_op_registry_imported")
    assert server.wiring.wire.ran, "the wiring fixture did not call the wrapped `wire`"
"""


def test_the_op_registry_is_imported_before_the_first_function_scoped_fixture(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(_REGISTRY_CONFTEST)
    pytester.makepyfile(test_inner=_REGISTRY_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=1)


_PROVIDER_TESTS = """
def test_a_function_left_in_the_llm_cache():
    from server.llm import client

    client._cached = lambda: None
"""


def test_a_function_left_in_the_llm_cache_fails_the_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _provider_clients_left_as_found  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_PROVIDER_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*test double in a provider cache: server.llm.client._cached*"])


_PROVIDER_KEY_TESTS = """
from server.core.provider_keys import install_provider_keys, saved_key_presence


def test_a_key_left_installed():
    install_provider_keys({"openai": "k"})
    assert saved_key_presence() == {"openai": True}


def test_the_next_test_finds_no_key():
    assert saved_key_presence() == {}
"""


def test_a_provider_key_left_installed_is_gone_before_the_next_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _provider_keys_left_empty  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_PROVIDER_KEY_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=2)


_REQUEST_REPO_TESTS = """
from contextvars import ContextVar

import pytest

from server.memory.domain import request_repo as rr

# A variable the guard does not name, which it resets only by finding every ContextVar.
rr._REQUEST_PROBE = ContextVar("loom_request_probe", default="")

MODULE = ("ffffffffff", ("repo:ffffffffff",), "claude-code", "s-module", "main", "ffffffffff")


def _publish(repo, client, lineage, branch):
    rr.set_request_repo(f"repo:{repo}")
    rr.set_request_repos(f"repo:{repo}")
    rr.set_request_client(client)
    rr.set_request_lineage(lineage)
    rr.set_request_branch(branch)
    rr._REQUEST_PROBE.set(repo)


def _published():
    return (
        rr.current_request_repo(),
        rr.current_request_repos(),
        rr.current_request_client(),
        rr.current_request_lineage(),
        rr.current_request_branch(),
        rr._REQUEST_PROBE.get(),
    )


@pytest.fixture(scope="module", autouse=True)
def _a_request_published_for_the_module():
    # Published before the guard's own setup for each test, so only the guard's reset keeps
    # it from the tests; checked at the end, so a guard that does not put it back errors.
    _publish("ffffffffff", "claude-code", "s-module", "main")
    yield
    assert _published() == MODULE


def test_a_request_left_published():
    _publish("0123456789", "codex", "s-abc", "feat/x")
    assert _published() == (
        "0123456789", ("repo:0123456789",), "codex", "s-abc", "feat/x", "0123456789"
    )


def test_the_next_test_starts_with_no_request():
    assert _published() == ("", (), "", "", "", "")
"""


def test_a_request_left_published_is_gone_before_the_next_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _request_repo_left_as_found  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_REQUEST_REPO_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=2)


_PASS_TESTS = """
import pytest

from server.core import org_registry
from server.workers import pass_context


@pytest.fixture(scope="module", autouse=True)
def _a_pass_bound_for_the_module():
    # Bound before the guard's own setup for each test, so only the guard's unbinding keeps
    # it from the tests; checked here at the end, so a guard that does not put it back after
    # a test errors.
    ctx = pass_context.begin("m")
    yield
    assert pass_context.current() is ctx and org_registry._pass.get()[0] == "m"
    pass_context.clear()


def test_a_pass_left_bound():
    pass_context.begin("w")


def test_a_registry_pass_left_bound():
    org_registry.begin_pass("r")


def test_the_next_test_starts_with_no_pass_bound():
    assert pass_context.current() is None and org_registry._pass.get() is None
"""


def test_a_pass_left_bound_fails_the_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _pass_context_left_as_found  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_PASS_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=3, errors=2)
    result.stdout.fnmatch_lines(
        [
            "*test left a pass of 'w' in pass_context and a pass of 'w' in org_registry bound*",
            "*test left a pass of 'r' in org_registry bound*",
        ]
    )


_SHAPE_TESTS = """
import pytest

from server.observability.budget_shape import (
    budget_shape_var,
    current_budget_shape,
    note_budget_shape,
)


@pytest.fixture(scope="module", autouse=True)
def _a_shape_noted_for_the_module():
    # Noted before the guard's own setup for each test, so only the guard's clearing keeps
    # it from the tests; checked at the end, so a guard that does not put it back errors.
    token = budget_shape_var.set("m")
    yield
    assert current_budget_shape() == "m"
    budget_shape_var.reset(token)


def test_a_shape_left_noted():
    note_budget_shape("decision")


def test_the_next_test_starts_with_no_shape():
    assert current_budget_shape() == ""
"""


def test_a_budget_shape_left_noted_fails_the_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _budget_shape_left_as_found  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_SHAPE_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*test left the budget shape 'decision' noted*"])


_HINT_TESTS = """
import pytest

from server.observability.ledger import _hint_code_var, current_hint_code, set_hint_context


@pytest.fixture(scope="module", autouse=True)
def _a_code_published_for_the_module():
    # Published before the guard's own setup for each test, so only the guard's clearing
    # keeps it from the tests; checked at the end, so a guard that does not put it back
    # errors.
    token = _hint_code_var.set("m")
    yield
    assert current_hint_code() == "m"
    _hint_code_var.reset(token)


def test_a_code_left_published():
    set_hint_context("x")


def test_the_next_test_starts_with_no_code():
    assert current_hint_code() == ""
"""


def test_a_hint_code_left_published_fails_the_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _hint_code_left_as_found  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_HINT_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*test left the mentor hint code 'x' published*"])


_WIRING_TESTS = """
import pytest

from server import wiring
from server.core import ch, pg, pg_mirrors

HELD = "loom.held_mirror"


async def _held_rows(_conn, keys):
    return []


async def _held_guard(sql, table, extra):
    return extra


def _held_only():
    return pg_mirrors.tables() == [HELD] and ch._STATEMENT_GUARDS == [_held_guard]


@pytest.fixture(scope="module", autouse=True)
def _wiring_held_for_the_module():
    # Registered before the guard's own setup for each test, so a guard that empties the
    # registry rather than putting back what was there drops them; checked at the end.
    pg_mirrors.register(pg_mirrors.Mirror(HELD, ("subject",), _held_rows))
    ch.add_statement_guard(_held_guard)
    yield
    assert _held_only()
    pg_mirrors.unregister(HELD)
    ch._STATEMENT_GUARDS.remove(_held_guard)


def test_a_command_wired_in_postgres_mode(monkeypatch):
    monkeypatch.setattr(pg, "enabled", lambda: True)
    wiring.wire()
    assert "loom.namespaces" in pg_mirrors.tables() and pg_mirrors.guard in ch._STATEMENT_GUARDS


def test_the_next_test_finds_the_wiring_as_it_was():
    assert _held_only()
"""


def test_postgres_mode_wiring_is_put_back_before_the_next_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        "from tests.unit.conftest import _postgres_wiring_left_as_found  # noqa: F401\n"
    )
    pytester.makepyfile(test_inner=_WIRING_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=2)


_LOOP_HOLD_TESTS = """
import asyncio
import time

from server.workers import loop_hold


def test_a_watch_that_saw_a_hold_a_minute_ago():
    loop = asyncio.new_event_loop()
    # A bound far longer than the test, so the thread notes no hold before the stop.
    stop = loop_hold.watch(loop, 60.0)
    loop_hold._note_hold(None, 60.0, time.monotonic() - 60)
    stop.set()
    loop.close()
    assert loop_hold.may_have_held(1.0) is False


def test_the_next_test_finds_no_watch():
    # As in a process where no watch ran: nothing rules a hold out.
    assert loop_hold.may_have_held(1.0) is True
    assert (loop_hold._watch_started, loop_hold._held_at) == (False, None)
"""


def test_a_loop_hold_watch_a_test_started_is_gone_for_the_next(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest("from tests.unit.conftest import _no_loop_hold_watch  # noqa: F401\n")
    pytester.makepyfile(test_inner=_LOOP_HOLD_TESTS)
    result = _inner_run(pytester)
    result.assert_outcomes(passed=2)

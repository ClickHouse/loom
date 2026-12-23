"""`pytest -p tests._no_skips` (`tests/_no_skips.py`): a run with a skipped test, or with
no test that passed, fails, so a nightly job whose stack did not answer is not green."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ("pytester",)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def cases(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makepyfile(
        test_cases="""
        import pytest

        def test_ran():
            pass

        @pytest.mark.skipif(True, reason="the stack does not answer")
        def test_skipped():
            pass
        """
    )
    pytester.syspathinsert(ROOT)
    return pytester


def test_a_run_where_every_case_passed_passes(cases: pytest.Pytester) -> None:
    result = cases.runpytest("-p", "tests._no_skips", "-p", "no:randomly", "-k", "ran")
    assert result.ret == pytest.ExitCode.OK


def test_a_skipped_case_fails_the_run(cases: pytest.Pytester) -> None:
    result = cases.runpytest("-p", "tests._no_skips", "-p", "no:randomly")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*1 passed and 1 skipped: every case must run*"])
    # Without the plugin the same run passes.
    assert cases.runpytest("-p", "no:randomly").ret == pytest.ExitCode.OK


def test_a_run_where_only_skips_ran_fails(cases: pytest.Pytester) -> None:
    result = cases.runpytest("-p", "tests._no_skips", "-p", "no:randomly", "-k", "skipped")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*0 passed and 1 skipped: every case must run*"])

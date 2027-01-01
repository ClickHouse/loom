"""`pytest -p tests._leakage_section --leakage-section FILE` (`tests/_leakage_section.py`):
the cross-principal leakage suite's failed cases as the content scale ladder's leakage
section, which its gate passes at none. A run with a skipped case writes none."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench import content_scale_gates as gates

pytest_plugins = ("pytester",)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def suite(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makepyfile(
        test_cross_principal_leakage="""
        import pytest

        def test_clean():
            pass

        def test_planted_cross_org_read():
            assert "zqcanary" not in "zqcanary of org A", "org B read org A's canary"

        @pytest.fixture
        def seed():
            raise RuntimeError("the canary was not written")

        def test_unseeded(seed):
            pass

        @pytest.mark.skipif(True, reason="ClickHouse's own authority alone")
        def test_skipped():
            pass
        """,
        test_other="def test_other_fails():\n    assert False\n",
    )
    pytester.syspathinsert(ROOT)
    return pytester


def _run(suite: pytest.Pytester, *args: str) -> tuple[pytest.RunResult, dict[str, int] | None]:
    out = suite.path / "leakage.json"
    result = suite.runpytest(
        "-p", "tests._leakage_section", "-p", "no:randomly", "--leakage-section", str(out), *args
    )
    return result, json.loads(out.read_text()) if out.exists() else None


def _section(suite: pytest.Pytester, *args: str) -> dict[str, int] | None:
    return _run(suite, *args)[1]


def test_a_planted_cross_org_read_counts_one_and_a_clean_run_none(
    suite: pytest.Pytester,
) -> None:
    planted = _section(suite, "test_cross_principal_leakage.py", "-k", "clean or planted")
    assert planted == {"cross_org_reads": 1}
    clean = _section(suite, "test_cross_principal_leakage.py", "-k", "clean")
    assert clean == {"cross_org_reads": 0}
    # The section is what the leakage gate reads.
    model = gates.Model()
    assert gates.leakage({"leakage": clean}, model).verdict == "pass"
    assert gates.leakage({"leakage": planted}, model).verdict == "fail"


def test_a_case_that_errors_counts(suite: pytest.Pytester) -> None:
    found = _section(suite, "test_cross_principal_leakage.py", "-k", "clean or unseeded")
    assert found == {"cross_org_reads": 1}


def test_a_skipped_case_leaves_no_section_and_says_so(suite: pytest.Pytester) -> None:
    out = suite.path / "leakage.json"
    out.write_text(json.dumps({"cross_org_reads": 0}))  # an earlier run's
    result, found = _run(suite, "test_cross_principal_leakage.py", "-k", "clean or skipped")
    assert found is None and not out.exists()
    result.stdout.fnmatch_lines(
        ["*1 skipped in test_cross_principal_leakage.py, so no leakage section*"]
    )
    # A case the stack cannot run, left out by name, is no skip.
    left_out = "--deselect=test_cross_principal_leakage.py::test_skipped"
    assert _section(suite, "test_cross_principal_leakage.py", left_out) == {"cross_org_reads": 2}


def test_only_the_leakage_files_cases_count(suite: pytest.Pytester) -> None:
    found = _section(
        suite, "test_cross_principal_leakage.py", "test_other.py", "-k", "clean or other"
    )
    assert found == {"cross_org_reads": 0}


def test_a_run_in_which_no_case_ran_leaves_no_section(suite: pytest.Pytester) -> None:
    out = suite.path / "leakage.json"
    out.write_text(json.dumps({"cross_org_reads": 0}))  # an earlier run's
    assert _section(suite, "test_cross_principal_leakage.py", "-k", "no_such_case") is None
    assert not out.exists()
    # So the gate fails the run as not measured.
    found = gates.leakage({}, gates.Model())
    assert [(c.verdict, c.detail) for c in found.checks] == [("fail", "not measured")]


def test_without_the_option_nothing_is_written(suite: pytest.Pytester) -> None:
    result = suite.runpytest("-p", "tests._leakage_section", "-p", "no:randomly", "-k", "clean")
    assert result.ret == pytest.ExitCode.OK
    assert not list(suite.path.glob("*.json"))

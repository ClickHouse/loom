"""`pytest -p tests._leakage_section --leakage-section FILE` (`tests/_leakage_section.py`):
the cross-principal leakage suite's failed cases, the cases that ran and those left out, as
the content scale ladder's leakage section, which its gate passes at no failed case and no
case left out but those it lists. A run with a skipped case, or one that did not finish,
writes none."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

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
        test_other="""
        def test_other_fails():
            assert False

        def test_other_left_out():
            pass
        """,
    )
    pytester.syspathinsert(ROOT)
    return pytester


def _run(
    suite: pytest.Pytester, *args: str, **kwargs: Any
) -> tuple[pytest.RunResult, dict[str, Any] | None]:
    out = suite.path / "leakage.json"
    result = suite.runpytest(
        "-p",
        "tests._leakage_section",
        "-p",
        "no:randomly",
        "--leakage-section",
        str(out),
        *args,
        **kwargs,
    )
    return result, json.loads(out.read_text()) if out.exists() else None


def _section(suite: pytest.Pytester, *args: str) -> dict[str, Any] | None:
    return _run(suite, *args)[1]


def _earlier_run(suite: pytest.Pytester) -> Path:
    out = suite.path / "leakage.json"
    out.write_text(json.dumps({"cross_org_reads": 0, "ran": 4, "left_out": []}))
    return out


def test_a_planted_cross_org_read_counts_one_and_a_clean_run_none(
    suite: pytest.Pytester,
) -> None:
    left_out = "--deselect=test_cross_principal_leakage.py::test_skipped"
    planted = _section(suite, "test_cross_principal_leakage.py", left_out, "-k", "not unseeded")
    assert planted == {
        "cross_org_reads": 1,
        "ran": 2,
        "left_out": ["test_skipped", "test_unseeded"],
    }
    clean = _section(suite, "test_cross_principal_leakage.py", "-k", "clean")
    assert clean is not None and clean["cross_org_reads"] == 0
    # The section is what the leakage gate reads, here with the cases left out listed.
    with pytest.MonkeyPatch.context() as mp:
        listed = [*planted["left_out"], *clean["left_out"]]
        mp.setattr(gates, "LEAKAGE_LEFT_OUT", dict.fromkeys(listed, "not served"))
        assert gates.leakage({"leakage": clean}, gates.Model()).verdict == "pass"
        assert gates.leakage({"leakage": planted}, gates.Model()).verdict == "fail"


def test_a_case_that_errors_counts(suite: pytest.Pytester) -> None:
    found = _section(suite, "test_cross_principal_leakage.py", "-k", "clean or unseeded")
    assert found is not None and (found["cross_org_reads"], found["ran"]) == (1, 2)


def test_a_case_left_out_is_named_and_fails_the_gate_unless_it_lists_the_case(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _section(suite, "test_cross_principal_leakage.py", "-k", "clean")
    assert found == {
        "cross_org_reads": 0,
        "ran": 1,
        "left_out": ["test_planted_cross_org_read", "test_skipped", "test_unseeded"],
    }
    judged = gates.leakage({"leakage": found}, gates.Model())
    assert [(c.name, c.verdict, c.detail) for c in judged.checks] == [
        ("cross-org reads", "pass", "0 over 1 cases"),
        (
            "cases left out",
            "fail",
            "test_planted_cross_org_read (not listed), test_skipped (not listed), "
            "test_unseeded (not listed)",
        ),
    ]
    listed = {
        "test_planted_cross_org_read": "needs a code repo",
        "test_skipped": "needs the assistant",
    }
    monkeypatch.setattr(gates, "LEAKAGE_LEFT_OUT", listed)
    judged = gates.leakage({"leakage": found}, gates.Model())
    assert judged.verdict == "fail"
    assert judged.checks[1].detail == (
        "test_planted_cross_org_read (needs a code repo), test_skipped (needs the assistant), "
        "test_unseeded (not listed)"
    )
    monkeypatch.setitem(listed, "test_unseeded", "needs the end-user issuer")
    judged = gates.leakage({"leakage": found}, gates.Model())
    assert judged.verdict == "pass"
    assert "test_unseeded (needs the end-user issuer)" in judged.checks[1].detail


def test_a_parametrized_case_left_out_is_named_by_its_function_as_the_gate_lists_it(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite.makepyfile(
        test_cross_principal_leakage="""
        import pytest

        def test_clean():
            pass

        @pytest.mark.parametrize("change", ["revoke", "detach"])
        def test_lapsed(change):
            pass
        """
    )
    left_out = "--deselect=test_cross_principal_leakage.py::test_lapsed"
    found = _section(suite, "test_cross_principal_leakage.py", left_out)
    assert found == {"cross_org_reads": 0, "ran": 1, "left_out": ["test_lapsed"]}
    assert gates.leakage({"leakage": found}, gates.Model()).verdict == "fail"
    monkeypatch.setattr(gates, "LEAKAGE_LEFT_OUT", {"test_lapsed": "its seed skips"})
    assert gates.leakage({"leakage": found}, gates.Model()).verdict == "pass"
    # One parameter left out names the function too, which the list covers whole.
    found = _section(suite, "test_cross_principal_leakage.py", "-k", "not detach")
    assert found == {"cross_org_reads": 0, "ran": 2, "left_out": ["test_lapsed"]}


def test_a_skipped_case_leaves_no_section_and_says_so(suite: pytest.Pytester) -> None:
    out = _earlier_run(suite)
    result, found = _run(suite, "test_cross_principal_leakage.py", "-k", "clean or skipped")
    assert found is None and not out.exists()
    result.stdout.fnmatch_lines(
        ["*1 skipped in test_cross_principal_leakage.py, so no leakage section*"]
    )
    skipped = "  test_cross_principal_leakage.py::test_skipped: ClickHouse's own authority alone"
    assert skipped in result.stdout.lines


def test_each_skipped_case_is_named_with_its_reason(suite: pytest.Pytester) -> None:
    suite.makepyfile(
        test_cross_principal_leakage="""
        import pytest

        def test_clean():
            pass

        def test_delegated():
            pytest.skip("the server under test has delegation off")

        @pytest.fixture
        def issuer():
            pytest.skip("no test end-user issuer")

        @pytest.mark.parametrize("token", ["a", "b"])
        def test_signed(issuer, token):
            pass

        @pytest.mark.xfail(reason="not served yet")
        def test_expected():
            assert False
        """
    )
    result, found = _run(suite, "test_cross_principal_leakage.py")
    assert found is None
    lines = result.stdout.lines
    count = next(i for i, line in enumerate(lines) if "tests._leakage_section:" in line)
    assert "4 skipped in test_cross_principal_leakage.py, so no leakage section" in lines[count]
    # Sorted by case, so two runs' summaries compare line by line.
    assert lines[count + 1 : count + 5] == [
        "  test_cross_principal_leakage.py::test_delegated: the server under test has "
        "delegation off",
        "  test_cross_principal_leakage.py::test_expected: xfail not served yet",
        "  test_cross_principal_leakage.py::test_signed[a]: no test end-user issuer",
        "  test_cross_principal_leakage.py::test_signed[b]: no test end-user issuer",
    ]


def test_an_interrupted_run_leaves_no_section(suite: pytest.Pytester) -> None:
    suite.makepyfile(
        test_cross_principal_leakage="""
        def test_clean():
            pass

        def test_interrupted():
            raise KeyboardInterrupt

        def test_not_reached():
            assert False, "org B read org A's canary"
        """
    )
    out = _earlier_run(suite)
    result, found = _run(suite, "test_cross_principal_leakage.py", no_reraise_ctrlc=True)
    assert result.ret == pytest.ExitCode.INTERRUPTED
    assert found is None and not out.exists()


def test_a_run_that_names_cases_by_id_or_runs_under_xdist_is_refused(
    suite: pytest.Pytester,
) -> None:
    # Cases named by id leave the others uncollected, so no section would name them.
    result, found = _run(suite, "test_cross_principal_leakage.py::test_clean")
    assert result.ret == pytest.ExitCode.USAGE_ERROR and found is None
    result.stderr.fnmatch_lines(["*name test_cross_principal_leakage.py whole*"])
    # An xdist worker deselects where the controller, which writes, does not see it.
    result, found = _run(suite, "test_cross_principal_leakage.py", "-n", "1")
    assert result.ret == pytest.ExitCode.USAGE_ERROR and found is None
    result.stderr.fnmatch_lines(["*run without xdist*"])


def test_only_the_leakage_files_cases_count(suite: pytest.Pytester) -> None:
    # Another file's case that fails does not count, and one deselected is not named.
    found = _section(
        suite, "test_cross_principal_leakage.py", "test_other.py", "-k", "clean or other_fails"
    )
    assert found == {
        "cross_org_reads": 0,
        "ran": 1,
        "left_out": ["test_planted_cross_org_read", "test_skipped", "test_unseeded"],
    }


def test_a_run_in_which_no_case_ran_leaves_no_section(suite: pytest.Pytester) -> None:
    out = _earlier_run(suite)
    assert _section(suite, "test_cross_principal_leakage.py", "-k", "no_such_case") is None
    assert not out.exists()
    # So the gate fails the run as not measured, as it does a section short of a figure.
    short = (
        {"cross_org_reads": 0, "left_out": []},
        {"cross_org_reads": 0, "ran": 1},
        {"ran": 1, "left_out": []},
    )
    for results in ({}, *({"leakage": section} for section in short)):
        found = gates.leakage(results, gates.Model())
        assert [(c.verdict, c.detail) for c in found.checks] == [("fail", "not measured")]


def test_each_case_the_gate_lets_a_run_leave_out_is_a_case_of_the_suite() -> None:
    text = (ROOT / "tests/integration/test_cross_principal_leakage.py").read_text()
    cases = set(re.findall(r"^(?:async )?def (test_\w+)\(", text, re.MULTILINE))
    assert gates.LEAKAGE_LEFT_OUT and set(gates.LEAKAGE_LEFT_OUT) <= cases


def test_without_the_option_nothing_is_written(suite: pytest.Pytester) -> None:
    result = suite.runpytest("-p", "tests._leakage_section", "-p", "no:randomly", "-k", "clean")
    assert result.ret == pytest.ExitCode.OK
    assert not list(suite.path.glob("*.json"))

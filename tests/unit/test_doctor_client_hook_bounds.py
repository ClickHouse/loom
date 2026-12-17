"""The hook bounds derive from a measured round trip; the
doctor names every hand-set override and what it does."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

import server.cli.doctor_client as dc


@pytest.fixture(autouse=True)
def _no_managed_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(dc._CLAUDE_MANAGED_DIRS, sys.platform, tmp_path / "managed")
    monkeypatch.setitem(dc._CLAUDE_MDM_DIRS, sys.platform, tmp_path / "mdm")


def test_an_override_in_the_managed_settings_names_who_changes_it(tmp_path: Path) -> None:
    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "managed-settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    ((_, _, line),) = dc.hook_override_check(tmp_path, {}, None)
    assert "ask whoever sets them" in line


def _texts(checks: list[tuple[str, str, str]]) -> list[str]:
    assert all(c[0] == "client:hook-override" and c[1] == dc.WARN for c in checks)
    return [c[2] for c in checks]


def test_no_overrides_no_lines(tmp_path: Path) -> None:
    assert dc.hook_override_check(tmp_path, {}, None) == []


def test_each_override_is_named_with_its_source_and_effect(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000", "LOOM_SHUNT_READ_CAP": "400"}})
    )
    out = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_EXIT_MS": "3000"}, None))
    assert len(out) == 3
    exit_line = next(t for t in out if t.startswith("LOOM_HOOK_EXIT_MS=3000"))
    assert "the environment" in exit_line and "redundant" in exit_line
    timeout_line = next(t for t in out if t.startswith("LOOM_HOOK_TIMEOUT_MS=8000"))
    assert "~/.claude/settings.json env" in timeout_line
    assert "hold a tool call for 8 s" in timeout_line and "round trip" in timeout_line
    cap_line = next(t for t in out if t.startswith("LOOM_SHUNT_READ_CAP=400"))
    assert "bench arm" in cap_line and "product default" in cap_line


def test_a_bound_below_the_floor_is_named_too(tmp_path: Path) -> None:
    out = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": "500"}, None))
    assert len(out) == 1 and "below the built-in floor" in out[0]


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
@pytest.mark.parametrize(
    "raw", ["abc", "0", "-5", "inf", "Infinity", "nan", "1_000", "-0x10", "0x", "1e"]
)
def test_a_value_that_is_not_a_positive_number_is_named_as_ignored(
    tmp_path: Path, name: str, raw: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: raw}, None))
    assert out.startswith(f"{name}={raw} in the environment")
    assert "not a finite positive number" in out and "hooks ignore it" in out
    assert "below the built-in floor" not in out


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
@pytest.mark.parametrize("raw", ["\x1f500", "\x85500"])
def test_a_control_character_prefix_is_not_stripped_before_the_hooks_rule_applies(
    tmp_path: Path, name: str, raw: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: raw}, None))
    assert out.startswith(f"{name}={raw!r} in the environment"), out
    assert "not a finite positive number" in out and "hooks ignore it" in out
    assert "below the built-in floor" not in out


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
def test_a_whitespace_only_value_is_named_as_ignored_and_shown(tmp_path: Path, name: str) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: "   "}, None))
    assert out.startswith(f"{name}='   ' in the environment")
    assert "not a finite positive number" in out and "hooks ignore it" in out


def test_a_padded_value_is_read_and_shown_trimmed(tmp_path: Path) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {"LOOM_HOOK_TIMEOUT_MS": " 8000 "}, None))
    assert out.startswith("LOOM_HOOK_TIMEOUT_MS=8000 in the environment:")
    assert "hold a tool call for 8 s" in out


def test_a_blank_read_cap_is_named_as_a_bench_arm(tmp_path: Path) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {"LOOM_SHUNT_READ_CAP": "   "}, None))
    assert out.startswith("LOOM_SHUNT_READ_CAP='   ' in the environment:")
    assert "bench arm" in out


def test_an_empty_value_is_unset(tmp_path: Path) -> None:
    env = {"LOOM_HOOK_TIMEOUT_MS": "", "LOOM_HOOK_EXIT_MS": ""}
    assert dc.hook_override_check(tmp_path, env, None) == []


@pytest.mark.parametrize("name", ["LOOM_HOOK_TIMEOUT_MS", "LOOM_HOOK_EXIT_MS"])
@pytest.mark.parametrize("raw", ["0x10", "0b11"])
def test_a_radix_literal_the_hooks_read_is_not_named_as_ignored(
    tmp_path: Path, name: str, raw: str
) -> None:
    (out,) = _texts(dc.hook_override_check(tmp_path, {name: raw}, None))
    assert "below the built-in floor" in out
    assert "not a finite positive number" not in out and "hooks ignore it" not in out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0x10", 16),
        ("0b11", 3),
        ("0O17", 15),
        ("1e3", 1000),
        ("5.", 5),
        (".5", 0.5),
        ("+5", 5),
        (" 42 ", 42),
        ("\ufeff42", 42),
        ("\u00a042\u00a0", 42),
        ("\x1f500", math.nan),
        ("\x85500", math.nan),
        ("\t7\n", 7),
        ("", 0),
        ("Infinity", math.inf),
        ("-Infinity", -math.inf),
        ("1e999", math.inf),
        ("1_000", math.nan),
        ("-0x10", math.nan),
        ("+0x10", math.nan),
        ("0x", math.nan),
        ("0b12", math.nan),
        ("1e", math.nan),
        ("inf", math.nan),
        ("nan", math.nan),
        ("1 2", math.nan),
    ],
)
def test_the_hook_bound_is_parsed_as_javascript_number_parses_it(raw: str, expected: float) -> None:
    got = dc._js_number(raw)
    assert math.isnan(got) if math.isnan(expected) else got == expected


def test_an_ignored_value_in_the_managed_settings_names_who_changes_it(tmp_path: Path) -> None:
    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "managed-settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_EXIT_MS": "abc"}})
    )
    ((_, _, line),) = dc.hook_override_check(tmp_path, {}, None)
    assert "not a finite positive number" in line and "ask whoever sets them" in line


def test_an_override_in_the_project_settings_names_that_file(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    (out,) = _texts(dc.hook_override_check(tmp_path, {}, project))
    assert out.startswith("LOOM_HOOK_TIMEOUT_MS=8000")
    assert f"{project / '.claude' / 'settings.json'} env" in out
    assert dc.hook_override_check(tmp_path, {}, tmp_path / "other") == []


def test_run_from_the_home_directory_an_override_is_named_once(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    (out,) = _texts(dc.hook_override_check(tmp_path, {}, tmp_path))
    assert "~/.claude/settings.json env" in out
    # its settings.local.json is the home directory's local settings and applies
    (tmp_path / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_EXIT_MS": "3000"}})
    )
    texts = _texts(dc.hook_override_check(tmp_path, {}, tmp_path))
    assert len(texts) == 2
    assert any(str(tmp_path / ".claude" / "settings.local.json") in t for t in texts)

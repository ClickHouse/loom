"""The `repo_audience_config` doctor line: an operator entry's audience grants that
changed without a new configuration generation, a maintainer's row included, an entry
older than the stored row, a row narrower than the entry at its generation, and an
unversioned configuration."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import doctor
from server.code.domain.audience import entry_digest
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig


def _entry(ns: str, grants: tuple[str, ...] | None, *, source: str = "config") -> RepoConfig:
    return RepoConfig(
        org="acme",
        namespace=ns,
        repo="acme/app",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
        source=source,
        audience_grants=grants,
    )


def _stored(
    ns: str,
    grants: tuple[str, ...],
    generation: int,
    *,
    source: str = "config",
    value: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """A row as the doctor reads it: the configuration's carries the digest of its
    entry's `value` (default: `grants`), a maintainer's (`op`) none."""
    return {
        "org": "acme",
        "namespace": ns,
        "audience_grants": list(grants),
        "source": source,
        # JSONEachRow quotes a UInt64
        "config_generation": str(generation),
        "config_digest": entry_digest("acme", ns, value or grants) if source == "config" else "",
    }


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The registry read the line takes before grading, recorded and never run: read."""
    reads: list[str] = []
    monkeypatch.setattr(doctor, "_read_code_registry", lambda: reads.append("registry"))
    monkeypatch.setattr(repos, "registry_unread", lambda: False)
    return reads


def _line(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[RepoConfig],
    rows: list[dict[str, Any]],
    generation: int,
    configured: dict[tuple[str, str], tuple[str, ...] | None] | None = None,
) -> tuple[str, str, str]:
    """The line for `entries` as this process serves them, `configured` their values as
    the configuration sets them (default: as served)."""
    asked: list[dict[str, Any]] = []

    def query(settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked.append(params)
        return rows

    as_set = configured or {(e.org, e.namespace): e.audience_grants for e in entries}
    monkeypatch.setattr(repos, "config_entries", lambda: entries)
    monkeypatch.setattr(repos, "configured_audience_grants", lambda: as_set)
    monkeypatch.setattr(doctor, "_doctor_ch_query", query)
    return doctor._doctor_repo_audience_check(SimpleNamespace(config_generation=generation))


def test_a_value_changed_at_the_same_generation_warns_and_names_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name, grade, detail = _line(
        monkeypatch,
        [_entry("app", ("group:eng", "public")), _entry("lib", ("group:eng",))],
        [_stored("app", ("group:eng",), 7), _stored("lib", ("group:eng",), 7)],
        7,
    )
    assert name == "repo_audience_config" and grade == doctor.WARN
    assert "configuration changed without a new generation" in detail
    assert "acme/app" in detail and "acme/lib" not in detail


def test_a_maintainer_s_row_at_the_same_generation_is_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the line reads only the rows the configuration wrote: a key added back
    at the generation a maintainer's row keeps applies only its narrowing, which
    readiness and health report as drift."""
    _, grade, detail = _line(
        monkeypatch,
        [_entry("app", ("group:eng",))],
        [_stored("app", ("group:eng",), 7, source="op")],
        7,
    )
    assert grade == doctor.WARN
    assert "configuration changed without a new generation: acme/app" in detail


def test_an_entry_older_than_the_stored_row_warns_and_names_the_generation_to_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry whose value never applies, as the stored row is at a newer
    generation, passes: a generation lowered below the release revision it replaced."""
    _, grade, detail = _line(
        monkeypatch,
        [_entry("app", ("group:ops",)), _entry("lib", ("group:eng",))],
        [_stored("app", ("group:eng",), 12), _stored("lib", ("group:eng",), 9)],
        5,
    )
    assert grade == doctor.WARN
    assert "configuration older than the stored one: acme/app keep" in detail
    assert "above 12" in detail and "acme/lib" not in detail


def test_an_unversioned_configuration_warns_that_a_change_only_narrows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, grade, detail = _line(
        monkeypatch, [_entry("app", ("group:eng",))], [_stored("app", ("group:eng",), 0)], 0
    )
    assert grade == doctor.WARN and "config_generation is 0" in detail


def test_a_registry_restriction_of_an_entry_naming_public_is_no_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the line digests the value a maintainer's restriction left the entry
    serving (its list without `public`) instead of the configured one the configuration
    step stored, and so warns of drift for a repository that step reads as applied."""
    configured = ("group:eng", "public")
    _, grade, _ = _line(
        monkeypatch,
        [_entry("app", ("group:eng",))],
        [_stored("app", configured, 7)],
        7,
        configured={("acme", "app"): configured},
    )
    assert grade == doctor.PASS


def test_a_row_a_restriction_left_without_public_warns_once_the_entry_serves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry that serves `public` again, its repository opened, passes while
    its row, stored at this generation with the entry's own value, still lacks it: only a
    newer generation stores it again. Until the registry is read the repository may still
    be restricted, so the line says nothing of it."""
    configured = ("group:eng", "public")
    row = _stored("app", ("group:eng",), 7, value=configured)
    _, grade, detail = _line(monkeypatch, [_entry("app", configured)], [row], 7)
    assert grade == doctor.WARN
    assert "stored narrower than the configuration: acme/app serve" in detail
    monkeypatch.setattr(repos, "registry_unread", lambda: True)
    assert _line(monkeypatch, [_entry("app", configured)], [row], 7)[1] == doctor.PASS


@pytest.mark.parametrize(
    ("entries", "rows"),
    [
        # stored at an older generation: this generation's pass applies it
        ([_entry("app", ("public",))], [_stored("app", ("group:eng",), 6)]),
        ([_entry("app", ("group:eng",))], [_stored("app", ("group:eng",), 7)]),
        # stored at a newer generation with this value: nothing left to apply
        ([_entry("app", ("group:eng",))], [_stored("app", ("group:eng",), 9)]),
        ([_entry("app", ("group:eng",))], []),
    ],
)
def test_an_applied_or_newer_configuration_passes(
    monkeypatch: pytest.MonkeyPatch, entries: list[RepoConfig], rows: list[dict[str, Any]]
) -> None:
    assert _line(monkeypatch, entries, rows, 7)[1] == doctor.PASS


def test_no_entry_with_the_key_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, registry: list[str]
) -> None:
    def query(*_: Any) -> list[dict[str, Any]]:
        raise AssertionError("no read without an entry that sets the key")

    monkeypatch.setattr(
        repos,
        "config_entries",
        lambda: [_entry("app", None), _entry("page", ("group:eng",), source="registry")],
    )
    monkeypatch.setattr(doctor, "_doctor_ch_query", query)
    _, grade, detail = doctor._doctor_repo_audience_check(SimpleNamespace(config_generation=0))
    assert grade == doctor.PASS and "no operator entry" in detail and registry == []


def test_an_unreadable_table_warns_and_the_line_is_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: Any) -> list[dict[str, Any]]:
        raise OSError("refused")

    monkeypatch.setattr(repos, "config_entries", lambda: [_entry("app", ("group:eng",))])
    monkeypatch.setattr(doctor, "_doctor_ch_query", boom)
    assert doctor._doctor_repo_audience_check(SimpleNamespace(config_generation=3))[1] == (
        doctor.WARN
    )
    assert "repo_audience_config" in [n for n, _, _ in doctor._doctor_ch_read_checks(None)]

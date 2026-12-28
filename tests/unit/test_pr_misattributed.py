"""A fork under its original's `repo` name may hold the original's pull requests from an
earlier build: the count `loom doctor` and the line at start report
(`server.code.app.pr_misattributed`). The statement runs in
`tests/integration/test_run_links.py`."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from server import boot
from server.cli import doctor
from server.code.app import pr_misattributed
from server.core import ch
from tests.unit.code_fixtures import repo_config


def _entry(ns: str, remote: str, repo: str = "Acme/w") -> Any:
    return repo_config(namespace=ns, repo=repo, git_remote=f"https://github.com/{remote}.git")


ORIGINAL = _entry("code-a", "Acme/w")
FORK = _entry("code-z-fork", "SomeFork/w")
LINE = (
    "pull requests stored for SomeFork/w (code-z-fork) that are most likely Acme/w's: 12; "
    "an earlier build read them by the entry's name"
)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """The namespaces the statement is asked about; the fork's holds 12 matching rows."""
    calls: list[tuple[str, list[str]]] = []

    class Repo:
        def __init__(self, _ch: Any) -> None:
            pass

        async def prs_shared_with(self, _org: str, ns: str, others: list[str]) -> int:
            calls.append((ns, others))
            return 12

    async def client_read(_purpose: str, read: Any) -> Any:
        return await read(None)

    monkeypatch.setattr(pr_misattributed, "CodeRepo", Repo)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(doctor, "_read_code_registry", lambda: None)
    monkeypatch.setattr(doctor, "_doctor_client_read", client_read)
    return calls


def _configured(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> None:
    monkeypatch.setattr(pr_misattributed, "configured_repos", lambda: list(entries))


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "server.boot"]


@pytest.mark.asyncio
async def test_the_log_line_names_the_fork_the_count_and_the_original(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    asked: list[tuple[str, list[str]]],
) -> None:
    _configured(monkeypatch, ORIGINAL, FORK)
    with caplog.at_level(logging.WARNING, logger="server.boot"):
        await boot.warn_fork_pr_history()
    assert _warnings(caplog) == [LINE]
    assert asked == [("code-z-fork", ["code-a"])]


def test_the_doctor_warns_with_the_same_line(
    monkeypatch: pytest.MonkeyPatch, asked: list[tuple[str, list[str]]]
) -> None:
    _configured(monkeypatch, ORIGINAL, FORK)
    assert doctor._doctor_fork_pr_history_check() == ("fork_pr_history", doctor.WARN, LINE)


@pytest.mark.parametrize(
    "entries",
    [
        [_entry("code-z-fork", "Acme/renamed")],
        [ORIGINAL, _entry("code-b", "Acme/w")],
        [ORIGINAL, _entry("code-z-fork", "SomeFork/w", repo="SomeFork/w")],
    ],
    ids=["renamed_alone", "one_remote", "own_name"],
)
def test_no_fork_beside_an_original_asks_nothing(
    monkeypatch: pytest.MonkeyPatch, asked: list[tuple[str, list[str]]], entries: list[Any]
) -> None:
    _configured(monkeypatch, *entries)
    line = doctor._doctor_fork_pr_history_check()
    assert line[1] == doctor.PASS and asked == []


@pytest.mark.asyncio
async def test_a_failing_read_at_start_does_not_stop_the_boot(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def unread() -> list[Any]:
        raise RuntimeError("registry unread")

    monkeypatch.setattr(pr_misattributed, "configured_repos", unread)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    with caplog.at_level(logging.WARNING, logger="server.boot"):
        await boot.warn_fork_pr_history()
    assert _warnings(caplog) == ["could not check forks' pull requests: registry unread"]

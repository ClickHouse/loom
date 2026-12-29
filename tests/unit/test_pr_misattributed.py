"""A fork under its original's `repo` name may hold the original's pull requests from an
earlier build (`server.code.app.pr_misattributed`): until the fork's own row is stored,
no merge lookup counts them, and `loom doctor` and the line at start report them. The
statements run in `tests/integration/test_run_links.py`."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import pytest

from server import boot
from server.cli import doctor
from server.code.app import pr_misattributed, run_links
from server.code.app.index import mirrors
from server.code.app.repo_scope import Repository
from server.code.domain.run_links import PendingCommit, RunRef
from server.code.store import index as code_index
from server.core import ch
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import repo_config

OLD_SHA, FORK_SHA = "c" * 40, "f" * 40
REPO_ID = "abc1234567"
T0 = datetime(2030, 3, 1, 12, 0, 0)


def _entry(ns: str, remote: str, repo: str = "Acme/w") -> Any:
    return repo_config(namespace=ns, repo=repo, git_remote=f"https://github.com/{remote}.git")


ORIGINAL = _entry("code-a", "Acme/w")
FORK = _entry("code-z-fork", "SomeFork/w")
LINE = (
    "pull requests stored for SomeFork/w (code-z-fork) that are most likely Acme/w's: 12; "
    "an earlier build read them by the entry's name"
)


class _Ledger:
    """PR 7 as the namespace's history holds it; `own` once the remote's read stored it."""

    def __init__(self) -> None:
        self.sha, self.own = OLD_SHA, False
        self.marks: list[str] = []

    async def pr_merges(
        self, _org: str, _ns: str, *, prs: Any, shas: Any, mark: str = ""
    ) -> list[dict[str, Any]]:
        self.marks.append(mark)
        row = {"pr_number": 7, "merge_commit_sha": self.sha, "merged_at": T0, "head_ref": "f"}
        return [row] if 7 in prs and (self.own or not mark) else []

    async def prs_by_head_refs(self, *_: Any) -> list[Any]:
        return []

    async def prs_by_head_sha(self, *_: Any) -> dict[str, Any]:
        return {}


def _configured(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> None:
    monkeypatch.setattr(pr_misattributed, "configured_repos", lambda: list(entries))


async def _lookups(monkeypatch: pytest.MonkeyPatch, ledger: _Ledger, cfg: Any) -> list[Any]:
    """PR 7's merge as `run.get`, a run's report and the resolver each read it."""

    async def readable(_org: str, ns: str) -> str:
        return ns

    async def reach(*_: Any) -> bool:
        return True

    async def marks(*_: Any) -> list[Any]:
        return [{"pr_number": 7, "namespace": "ns", "run_id": "r1", "branch": "f", "source": "x"}]

    async def no_mirror(_cfg: Any) -> str:
        return ""

    marker = {
        "repo_id": REPO_ID, "pr_number": 7, "sha": "", "branch": "feat/x", "subject": "",
        "committed_at": None, "state": "linked", "source": "explicit", "merged": False,
        "merge_sha": "", "merged_at": None, "recorded_at": T0, "resolved_at": None,
    }  # fmt: skip
    repository = Repository(REPO_ID, "Acme/w", cfg.namespace)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(run_links, "repositories_by_id", lambda _org: {REPO_ID: repository})
    monkeypatch.setattr(run_links, "trunk_namespace_of", lambda _org, ns: ns)
    monkeypatch.setattr(run_links, "readable_repo_namespace", readable)
    monkeypatch.setattr(run_links, "row_reach", reach)
    monkeypatch.setattr(run_links.store, "markers_for_runs", marks)
    monkeypatch.setattr(mirrors, "dir_on_disk", no_mirror)
    monkeypatch.setattr(code_index, "CodeRepo", lambda *_: ledger)
    RecordingCH().on("FROM loom.code_run_links FINAL", [marker]).install(
        monkeypatch, "server.code.app.run_links"
    )
    [pr] = (await run_links.for_run("o", "ns", "r1", REPO_ID)).prs
    blank = dict.fromkeys(RunRef.__dataclass_fields__, "")
    run = RunRef(**{**blank, "org": "o", "repo_id": REPO_ID})
    reported = await run_links._merge_times(run, [7], [])
    pending = [PendingCommit("ns", "r1", "a" * 40, "f", T0)]
    _ev, facts, _ = await run_links._evidence(cfg, ledger, REPO_ID, pending)
    return [pr.merge_sha if pr.merged else "", reported, facts]


@pytest.mark.asyncio
async def test_a_run_of_the_fork_is_pending_until_the_forks_own_merge_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configured(monkeypatch, ORIGINAL, FORK)
    ledger = _Ledger()
    assert await _lookups(monkeypatch, ledger, FORK) == ["", {}, {}]
    assert ledger.marks == ["pr_links:remote_history"] * 3
    ledger.sha, ledger.own = FORK_SHA, True
    assert await _lookups(monkeypatch, ledger, FORK) == [FORK_SHA, {7: T0}, {7: (T0, FORK_SHA)}]


@pytest.mark.parametrize(
    "entries",
    [[_entry("code-z-fork", "Acme/renamed")], [ORIGINAL, _entry("code-b", "Acme/w")]],
    ids=["renamed_alone", "one_remote"],
)
@pytest.mark.asyncio
async def test_any_other_entry_answers_as_before_and_reads_no_mark(
    monkeypatch: pytest.MonkeyPatch, entries: list[Any]
) -> None:
    _configured(monkeypatch, *entries)
    ledger = _Ledger()
    answers = await _lookups(monkeypatch, ledger, entries[0])
    assert answers == [OLD_SHA, {7: T0}, {7: (T0, OLD_SHA)}]
    assert ledger.marks == [""] * 3


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces the count is asked of; the fork's holds 12 rows from before the mark."""
    calls: list[str] = []

    class Repo:
        def __init__(self, _ch: Any) -> None:
            pass

        async def prs_before_mark(self, _org: str, ns: str, _mark: str) -> int:
            calls.append(ns)
            return 12

    async def client_read(_purpose: str, read: Any) -> Any:
        return await read(None)

    monkeypatch.setattr(pr_misattributed, "CodeRepo", Repo)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(doctor, "_read_code_registry", lambda: None)
    monkeypatch.setattr(doctor, "_doctor_client_read", client_read)
    return calls


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "server.boot"]


@pytest.mark.asyncio
async def test_the_log_line_names_the_fork_the_count_and_the_original(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, asked: list[str]
) -> None:
    _configured(monkeypatch, ORIGINAL, FORK)
    with caplog.at_level(logging.WARNING, logger="server.boot"):
        await boot.warn_fork_pr_history()
    assert _warnings(caplog) == [LINE]
    assert asked == ["code-z-fork"]


def test_the_doctor_warns_with_the_same_line(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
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
    monkeypatch: pytest.MonkeyPatch, asked: list[str], entries: list[Any]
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

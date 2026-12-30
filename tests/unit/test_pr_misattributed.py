"""A GitHub entry whose remote names another repository than its `repo` may hold pull
requests an earlier build read by that name (`server.code.app.pr_misattributed`): until the
remote's own row is stored, no lookup counts them, and `loom doctor` and the line at start
report them. The statements run in `tests/integration/test_run_links.py`."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server import boot
from server.cli import doctor
from server.clients import github
from server.clients.github import GhItem
from server.code.app import closing, pr_misattributed, run_links
from server.code.app.index import mirrors
from server.code.app.repo_scope import Repository
from server.code.domain.run_links import Decision, PendingCommit, RunRef, decide
from server.code.store import index as code_index
from server.code.workers import pr_history as worker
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
    "12 pull requests stored for SomeFork/w (code-z-fork) were read from Acme/w, the entry's "
    "name, by an earlier build, or from an earlier remote; they may be another repository's"
)
# The fork beside its original, and left alone (the original removed, or a renamed repository).
NAMED = pytest.mark.parametrize("entries", [[ORIGINAL, FORK], [FORK]], ids=["beside", "alone"])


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

    async def prs_by_head_refs(self, *_: Any, mark: str = "") -> list[dict[str, Any]]:
        self.marks.append(mark)
        row = {"pr_number": 7, "branch_key": "f", "merged_at": T0}
        return [row] if self.own or not mark else []

    async def prs_by_head_sha(self, *_: Any, mark: str = "") -> dict[str, set[int]]:
        self.marks.append(mark)
        return {"a" * 40: {7}} if self.own or not mark else {}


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
    ev, facts, _ = await run_links._evidence(cfg, ledger, REPO_ID, pending)
    # What the resolver links the commit to by its branch or head alone.
    by_commit = decide(pending[0], replace(ev, markers={}))
    return [pr.merge_sha if pr.merged else "", reported, facts, by_commit]


@NAMED
@pytest.mark.asyncio
async def test_a_run_is_pending_until_the_remotes_own_row_is_read(
    monkeypatch: pytest.MonkeyPatch, entries: list[Any]
) -> None:
    _configured(monkeypatch, *entries)
    ledger = _Ledger()
    assert await _lookups(monkeypatch, ledger, FORK) == ["", {}, {}, None]
    assert ledger.marks == ["pr_links:remote_history"] * 5
    ledger.sha, ledger.own = FORK_SHA, True
    answers = [FORK_SHA, {7: T0}, {7: (T0, FORK_SHA)}, Decision(7, "branch")]
    assert await _lookups(monkeypatch, ledger, FORK) == answers


@pytest.mark.parametrize(
    "entries",
    [
        [ORIGINAL, _entry("code-b", "Acme/w")],
        [_entry("code-z-fork", "SomeFork/w", repo="SomeFork/w"), ORIGINAL],
    ],
    ids=["one_remote", "own_name"],
)
@pytest.mark.asyncio
async def test_an_entry_named_as_its_remote_answers_as_before_and_reads_no_mark(
    monkeypatch: pytest.MonkeyPatch, entries: list[Any]
) -> None:
    _configured(monkeypatch, *entries)
    ledger = _Ledger()
    answers = await _lookups(monkeypatch, ledger, entries[0])
    assert answers == [OLD_SHA, {7: T0}, {7: (T0, OLD_SHA)}, Decision(7, "branch")]
    assert ledger.marks == [""] * 5


@pytest.mark.asyncio
async def test_the_items_sync_marks_the_ledger_before_it_builds_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []

    async def items(*_: Any, **__: Any) -> list[Any]:
        at = T0.replace(tzinfo=None)
        return [GhItem(7, True, "open", "", "a", "t", [], at, None, None, at)]

    async def note(*_: Any) -> None:
        done.append("mark")

    def build(*_: Any, **__: Any) -> dict[str, Any]:
        done.append("row")
        return {}

    class Repo:
        async def get_state(self, *_: Any) -> str:
            return ""

        async def set_state(self, *_: Any) -> None:
            pass

        async def pr_heads_by_number(self, *_: Any) -> dict[int, Any]:
            return {}

        async def insert_rows(self, *_: Any) -> None:
            pass

    class Keep:
        async def blank(self, *_: Any) -> None:
            pass

        async def audit(self) -> None:
            pass

    cfg = repo_config(
        namespace="code-z-fork", repo="Acme/w", github_token="t",
        git_remote="https://github.com/SomeFork/w.git",
    )  # fmt: skip
    monkeypatch.setattr(settings, "code_gh_items_enabled", True)
    monkeypatch.setattr(github, "github_items_since", items)
    monkeypatch.setattr(closing, "note_remote", note)
    monkeypatch.setattr(code_index, "build_row", build)
    await worker._sync_items(cfg, Repo(), worker.CodePrHistoryResult(), Keep())
    assert done == ["mark", "row"]


@pytest.mark.parametrize("error", [None, github.GitHubError("404")], ids=["no_prs", "no_answer"])
@pytest.mark.asyncio
async def test_a_sync_that_stores_nothing_marks_the_ledger_with_the_new_fork(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    """Fails when an entry moved to a fork without pull requests of its own keeps the first
    fork's mark, so that the first fork's pull requests go on counting."""
    state = {closing.REMOTE_HISTORY: "SomeFork/w"}

    class Repo:
        async def get_state(self, _org: str, _ns: str, key: str) -> str:
            return state.get(key, "")

        async def set_state(self, _org: str, _ns: str, key: str, value: str) -> None:
            state[key] = value

    async def merged(*_: Any) -> list[Any]:
        if error:
            raise error
        return []

    monkeypatch.setattr(worker, "_merged_prs", merged)
    cfg = _entry("code-z-fork", "NextFork/w")
    answered = await worker._sync_repo(cfg, Repo(), worker.CodePrHistoryResult(), None)  # type: ignore[arg-type]
    assert answered is (error is None)
    assert state == {closing.REMOTE_HISTORY: "NextFork/w"}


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


@NAMED
@pytest.mark.asyncio
async def test_the_log_line_names_the_remote_the_count_and_the_entrys_name(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    asked: list[str],
    entries: list[Any],
) -> None:
    _configured(monkeypatch, *entries)
    with caplog.at_level(logging.WARNING, logger="server.boot"):
        await boot.warn_fork_pr_history()
    assert _warnings(caplog) == [LINE]
    assert asked == ["code-z-fork"]


@NAMED
def test_the_doctor_warns_with_the_same_line(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], entries: list[Any]
) -> None:
    _configured(monkeypatch, *entries)
    assert doctor._doctor_fork_pr_history_check() == ("fork_pr_history", doctor.WARN, LINE)


@pytest.mark.parametrize(
    "entries",
    [
        [ORIGINAL, _entry("code-b", "Acme/w")],
        [ORIGINAL, _entry("code-z-fork", "SomeFork/w", repo="SomeFork/w")],
    ],
    ids=["one_remote", "own_name"],
)
def test_entries_named_as_their_remotes_ask_nothing(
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

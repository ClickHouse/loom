"""`loom evaluate memory` against a scripted server: which answer passes a step, what a wrong
one prints, and that the run writes nothing before it can start and removes what it made."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import evaluate
from server.cli._ch import ClickHouseUnreachable, OrgNotHeld
from server.code.app import repo_admin
from server.settings import settings
from tests.unit.login_session import empty_home

URL = "http://loom.test"
# The first version ends 908 ns into its microsecond: a float of it reads the next one.
FIRST = 1_798_035_323_883_574_908
Body = dict[str, Any]
Answer = tuple[int, Body]


class FakeServer:
    """A server that keeps each namespace's one key as its versions, oldest first. `wrong`
    rewrites the answer of an op, for the requests its function picks."""

    def __init__(self) -> None:
        self.rows: dict[str, list[Body]] = {}
        self.posts: list[tuple[str, Body]] = []
        self.label = "iso:test"
        self.wrong: dict[str, Callable[[Body, Answer], Answer]] = {}

    def get(self, url: str, token: str, timeout: float = 5.0) -> Answer:
        return 200, {"status": "ok", "instance_label": self.label}

    def post(self, base_url: str, op: str, body: Body, token: str, timeout: float = 90.0) -> Answer:
        self.posts.append((op, body))
        answer = 200, self._answers(op, body)
        if op == "memory.set" and body["agent"] == "agent-b":
            answer = 409, {"detail": {"code": "PINNED_CONFLICT", "message": "it is pinned"}}
        return self.wrong[op](body, answer) if op in self.wrong else answer

    def _write(self, namespace: str, **row: Any) -> Body:
        rows = self.rows.setdefault(namespace, [])
        version = FIRST + len(rows) * 2 * 10**9
        at = datetime.fromisoformat(evaluate.written_at(version)).replace(tzinfo=None).isoformat()
        rows.append({**row, "version": version, "written_at": at, "status": "active"})
        return rows[-1]

    def _answers(self, op: str, body: Body) -> Body:
        rows = self.rows.get(body.get("namespace", ""), [])
        if op == "memory.set" and body["agent"] == "agent-a":
            kept = ("memory_key", "value", "pinned", "files")
            return self._write(body["namespace"], **{k: body.get(k) for k in kept})
        if op == "memory.update":
            return self._write(body["namespace"], **{**rows[-1], "value": body["value"]})
        if op == "memory.get" and (then := body.get("known_as_of")):
            at = datetime.fromisoformat(then).replace(tzinfo=None).isoformat()
            return [r for r in rows if r["written_at"] <= at][-1]
        if op == "memory.get":
            return rows[-1]
        if op == "memory.history":
            return {"rows": rows[::-1]}
        if op == "memory.search":
            if "retry_delay" not in body["query"]:
                return {"results": [], "abstain": True}
            return {"results": [{**rows[-1], "content_excerpt": rows[-1]["value"]}]}
        if op == "memory.for_file":
            return {"hits": rows[-1:]}
        if op == "erasure.request":
            self.rows.pop(body["scope_value"], None)
            return {"status": "completed"}
        return {}

    def ops(self, op: str) -> list[Body]:
        return [body for sent, body in self.posts if sent == op]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeServer:
    empty_home(monkeypatch, tmp_path)
    server = FakeServer()

    def shipped(run: evaluate.Run, *argv: str, expected: str = "") -> None:
        if argv[0] == "import":
            server.rows[run.copy] = server.rows[run.namespace][-1:]

    monkeypatch.setattr(evaluate, "_get_json", server.get)
    monkeypatch.setattr(evaluate, "_post_json", server.post)
    monkeypatch.setattr(evaluate, "_shipped", shipped)
    monkeypatch.setattr(evaluate, "instance_label", lambda: "iso:test")
    monkeypatch.setattr(evaluate, "run_control_connected", lambda run, **_: None)
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "repos" / "self"))
    (tmp_path / "repos").mkdir()
    return server


def _run(*flags: str) -> int:
    parser = argparse.ArgumentParser(prog="loom")
    evaluate.register_evaluate_cli(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["evaluate", "memory", "--server-url", URL, *flags])
    return int(args.func(args))


def _failed(capsys: pytest.CaptureFixture[str]) -> list[int]:
    """The steps that did not pass, read from a `--json` run's standard output."""
    steps = json.loads(capsys.readouterr().out)["steps"]
    return [s["n"] for s in steps if s["status"] != "pass"]


def test_every_step_passes_against_a_faithful_server(
    fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run() == 0
    out = capsys.readouterr().out
    first, copy = (body["namespace"] for body in fake.ops("namespace.register"))
    assert out.splitlines()[0] == (
        f"Loom memory evaluation on {URL} (dev/{first}, removed at the end)"
    )
    assert 'before? "waits 2 seconds", from 14:15:23 to 14:15:25 UTC' in out
    assert "refused (409 PINNED_CONFLICT)\n        A plain write cannot replace" in out
    assert "7 of 7 passed" in out and "FAIL" not in out
    assert out.rstrip().endswith(f"loom evaluate memory --server-url {URL} --part-two")
    # A search that names an agent reads that agent's own memories alone, and one that names
    # no scope reads the server's default, which can be every namespace of the caller.
    assert all("agent" not in body for body in fake.ops("memory.search"))
    assert {body.get("namespace_scope") for body in fake.ops("memory.search")} == {"this"}
    assert {body["kind"] for body in fake.ops("namespace.register")} == {"bench"}
    erased = [body["scope_value"] for body in fake.ops("erasure.request")]
    assert erased == [first, copy] == [b["namespace"] for b in fake.ops("namespace.delete")]
    assert not fake.rows


def _stale(body: Body, answer: Answer) -> Answer:
    """The search still answers the first text."""
    for result in answer[1]["results"]:
        result["content_excerpt"] = evaluate.WAS
    return answer


def _now(body: Body, answer: Answer) -> Answer:
    return 200, {**answer[1], "value": evaluate.NOW}


def _accepted(body: Body, answer: Answer) -> Answer:
    return 200, {**answer[1], "status": "active"}


def _unpinned_copy(body: Body, answer: Answer) -> Answer:
    return 200, {**answer[1], "pinned": not body["namespace"].endswith("-copy")}


@pytest.mark.parametrize(
    ("op", "wrong", "step", "expected", "got"),
    [
        ("memory.for_file", lambda *_: (200, {"hits": []}), 2, "for_file answers", "[]"),
        ("memory.search", _stale, 3, "none says 2 seconds", "waits 2 seconds"),
        ("memory.get", _now, 4, "waits 2 seconds", "waits 5 seconds"),
        ("memory.set", _accepted, 5, "409 PINNED_CONFLICT", "HTTP 200"),
        ("memory.get", _unpinned_copy, 6, "'pinned': True", "'pinned': False"),
    ],
    ids=["for-file", "stale-recall", "no-past", "pin-replaced", "pin-lost-in-export"],
)
def test_a_wrong_answer_fails_its_step_and_the_run_goes_on(
    fake: FakeServer,
    capsys: pytest.CaptureFixture[str],
    op: str,
    wrong: Callable[[Body, Answer], Answer],
    step: int,
    expected: str,
    got: str,
) -> None:
    fake.wrong[op] = wrong
    assert _run("--json") == 1
    report = json.loads(capsys.readouterr().out)
    (failed,) = [s for s in report["steps"] if s["status"] != "pass"]
    assert (failed["n"], failed["status"]) == (step, "fail")
    assert expected in failed["expected"] and got in failed["got"]
    assert (report["passed"], report["failed"], report["removed"]) == (6, 1, True)


def test_a_standard_tokens_refused_import_fails_step_6_naming_a_persons_token(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Standard token's import is refused 422 label_too_wide with cause unstored. Fails
    when step 6 says only what the import printed, and not that a person's token passes."""
    refused = (
        "422 VALIDATION_FAILED: This write's label would name evaluate-1, and this build "
        "stores no labelled write; nothing was stored."
    )

    def shipped(run: evaluate.Run, *argv: str, expected: str = "") -> None:
        if argv[0] == "import":
            raise evaluate.Failed(expected, f"exit 1: {refused}")

    monkeypatch.setattr(evaluate, "_shipped", shipped)
    assert _run() == 1
    out = capsys.readouterr().out
    assert "FAIL  6 Exported to Markdown" in out and "6 of 7 passed" in out
    assert f"expected: {evaluate.IMPORTED}\n        got: exit 1: {refused}" in out
    assert "My coding agent" in evaluate.IMPORTED and "--user-token" in evaluate.IMPORTED


def test_a_write_held_for_review_fails_step_1_and_skips_what_needs_it(
    fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.wrong["memory.set"] = lambda _, answer: (200, {**answer[1], "status": "proposed"})
    assert _run() == 1
    out = capsys.readouterr().out
    assert "FAIL  1 Agent A recorded" in out and "'status': 'proposed'" in out
    assert "skip  4 needs step 1\n" in out and "pass  Control: " in out
    assert "1 of 7 passed" in out


def test_the_control_fails_when_search_returns_a_result(
    fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    def answers_anything(body: Body, answer: Answer) -> Answer:
        found = {"memory_key": evaluate.KEY, "content_excerpt": evaluate.NOW}
        return answer if body["query"] == evaluate.QUESTION else (200, {"results": [found]})

    fake.wrong["memory.search"] = answers_anything
    assert _run("--json") == 1
    assert _failed(capsys) == [0]


def test_an_answer_without_results_fails(
    fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.wrong["memory.search"] = lambda *_: (200, {"abstain": True})
    assert _run("--json") == 1
    assert _failed(capsys) == [2, 3, 0]


@pytest.mark.parametrize("broken", [RuntimeError, KeyboardInterrupt])
def test_namespaces_are_removed_after_a_failure(
    fake: FakeServer, capsys: pytest.CaptureFixture[str], broken: type[BaseException]
) -> None:
    def breaks(*_: Any) -> Answer:
        raise broken

    fake.wrong["memory.history"] = breaks
    if broken is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            _run()
    else:
        assert _run("--json") == 1
        assert _failed(capsys) == [4]
    made = [body["namespace"] for body in fake.ops("namespace.register")]
    assert [body["scope_value"] for body in fake.ops("erasure.request")] == made


def test_a_refused_removal_prints_the_command_and_keeps_the_exit_code(
    fake: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.wrong["erasure.request"] = lambda *_: (200, {"status": "failed"})
    assert _run("--json") == 0
    printed = capsys.readouterr()
    first, copy = (body["namespace"] for body in fake.ops("namespace.register"))
    assert (
        "Not removed. To remove it: loom namespaces-gc --org dev --include-registered "
        f"--idle-hours 0 --erase --namespace {first} --namespace {copy}"
    ) in printed.err
    assert json.loads(printed.out)["removed"] is False
    assert not fake.ops("namespace.delete")  # the idle clean-up finds an active row


@pytest.mark.parametrize(
    ("status", "says"),
    [
        (401, f"not signed in; run `loom login --server {URL}`"),
        (403, "This token cannot create a namespace."),
        (0, "namespace.register: no answer"),
    ],
)
def test_no_namespace_right_exits_2_before_any_write(
    fake: FakeServer, capsys: pytest.CaptureFixture[str], status: int, says: str
) -> None:
    fake.wrong["namespace.register"] = lambda *_: (status, {})
    assert _run() == 2
    printed = capsys.readouterr()
    assert says in printed.err and not printed.out
    assert [op for op, _ in fake.posts] == ["namespace.register"]


def _unreachable(run: object, **_: Any) -> None:
    raise ClickHouseUnreachable("no store")


@pytest.mark.parametrize("missing", ["label", "directory", "store"])
def test_part_two_outside_the_container_writes_nothing(
    fake: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    if missing == "label":
        fake.label = "deploy:standalone"
    elif missing == "directory":
        (tmp_path / "repos").rmdir()
    else:
        monkeypatch.setattr(evaluate, "run_control_connected", _unreachable)
    assert _run("--part-two") == 2
    assert "exec loom loom evaluate memory --part-two" in capsys.readouterr().err
    assert not fake.posts


@pytest.mark.parametrize("storage", ["chdb", "clickhouse"], ids=["lite-shell", "plain-shell"])
def test_part_two_under_loom_lite_says_it_does_not_run_there(
    fake: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    storage: str,
) -> None:
    """A server `loom lite` started carries its `lite:<port>` label, which a shell does not,
    and part two would open the stores the server holds: the line says why, not where a
    container would run it. A shell with none of Lite's settings knows it by the label."""
    fake.label = "lite:7777"
    monkeypatch.setattr(settings, "storage", storage)
    connects: list[object] = []
    monkeypatch.setattr(evaluate, "run_control_connected", lambda *a, **_: connects.append(a))
    assert _run("--part-two") == 2
    assert capsys.readouterr().err == evaluate.NOT_UNDER_LITE + "\n"
    assert not fake.posts and not connects


@pytest.mark.parametrize(
    "off", ["code_ingest_enabled", "code_self_service_enabled", "memory_code_links_enabled"]
)
def test_part_two_names_the_setting_that_is_off(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], off: str
) -> None:
    monkeypatch.setattr(settings, off, False)
    assert _run("--part-two") == 2
    assert f"`LOOM_{off.upper()}` is off." in capsys.readouterr().err
    assert not fake.posts


class CodePlane:
    """The workers of the scripted server: a repository's memory reads each of `states` in
    turn, one read each, then the last one for good; `changed` names the commit `since`, or
    the checkout's head, and `memory.for_file` answers `code_state`."""

    def __init__(self, fake: FakeServer, monkeypatch: pytest.MonkeyPatch, states: list[str]):
        self.states = states
        self.since = ""
        self.code_state = "changed"
        self.repo: dict[str, str] = {}
        self.clock = 0.0
        fake.wrong["memory.get"] = self._read
        fake.wrong["memory.for_file"] = self._hits
        monkeypatch.setattr(evaluate, "run_connected", self._connected)
        monkeypatch.setattr(repo_admin, "register_local_checkout", self._register)
        monkeypatch.setattr(evaluate, "_monotonic", lambda: self.clock)
        monkeypatch.setattr(evaluate, "_sleep", self._sleep)

    @staticmethod
    def _connected(run: Callable[[Any], Awaitable[Any]], **_: Any) -> None:
        async def go() -> None:
            await run(None)

        asyncio.run(go())

    async def _register(self, org: str, namespace: str, **repo: str) -> None:
        self.repo = {"namespace": namespace, **repo}

    def _sleep(self, seconds: float) -> None:
        self.clock += seconds

    def _head(self) -> str:
        git = ["git", "-C", self.repo["path"], "rev-parse", "HEAD"]
        return subprocess.check_output(git, text=True).strip()

    def _read(self, body: Body, answer: Answer) -> Answer:
        if body["namespace"] != self.repo.get("namespace"):
            return answer
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        since = (self.since or self._head()) if state == "changed" else ""
        code = [{"state": state, "changed_since": since}] if state else []
        return 200, {**answer[1], "code": code}

    def _hits(self, body: Body, answer: Answer) -> Answer:
        return 200, {"hits": [{**hit, "code_state": self.code_state} for hit in answer[1]["hits"]]}


def _not_a_repo(*_: Any) -> Answer:
    return 422, {"detail": {"code": "NOT_A_REPO", "message": "not a repository index"}}


def test_part_two_waits_for_the_change_and_removes_the_repository(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plane = CodePlane(fake, monkeypatch, ["", "fresh", "fresh", "changed"])
    assert _run("--part-two") == 0
    out = capsys.readouterr().out
    assert "pass  7 The code changed, and the memory reads Code changed since " in out
    assert "8 of 8 passed in 20 s.\n" in out  # one wait of 10 s before each state
    (removed,) = fake.ops("code.repo.remove")
    assert removed["confirm"] == removed["namespace"] == plane.repo["namespace"]
    assert not Path(plane.repo["path"]).exists()


def test_a_wait_that_ends_fails_the_step_with_the_last_state(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    CodePlane(fake, monkeypatch, ["", "fresh"])
    assert _run("--part-two", "--json") == 1
    (step,) = [s for s in json.loads(capsys.readouterr().out)["steps"] if s["status"] == "fail"]
    waits = settings.memory_code_links_interval_seconds + settings.memory_code_links_settle_seconds
    seconds = settings.code_ingest_interval_seconds + waits + 180
    assert step["got"] == f"fresh after {seconds} s"
    assert fake.ops("code.repo.remove")


@pytest.mark.parametrize(
    ("field", "answer", "expected"),
    [
        ("since", "0" * 40, "changed since "),
        ("code_state", "", "memory.for_file reads changed"),
    ],
    ids=["another-commit", "no-state-for-the-file"],
)
def test_a_change_read_wrong_fails_step_7(
    fake: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    answer: str,
    expected: str,
) -> None:
    setattr(CodePlane(fake, monkeypatch, ["fresh", "changed"]), field, answer)
    assert _run("--part-two", "--json") == 1
    (failed,) = [s for s in json.loads(capsys.readouterr().out)["steps"] if s["status"] != "pass"]
    assert (failed["n"], failed["status"]) == (7, "fail")
    assert failed["expected"].startswith(expected) and answer in failed["got"]


def test_a_refused_connection_fails_step_7_and_the_run_still_reports(
    fake: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuses(*_: Any, **__: Any) -> None:
        raise OrgNotHeld("refusing: another cell holds dev")

    monkeypatch.setattr(evaluate, "run_connected", refuses)
    fake.wrong["code.repo.remove"] = _not_a_repo  # nothing was registered
    assert _run("--part-two", "--json") == 1
    printed = capsys.readouterr()
    report = json.loads(printed.out)
    assert "another cell holds dev" in report["steps"][-1]["got"]
    assert (report["passed"], report["failed"], report["removed"]) == (7, 1, True)
    assert "FAIL  7 The code changed" in printed.err and "7 of 8 passed" in printed.err
    assert not list((tmp_path / "repos" / "self").iterdir())


def test_a_registered_repository_the_server_does_not_know_is_reported_as_left(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plane = CodePlane(fake, monkeypatch, ["fresh", "changed"])
    fake.wrong["code.repo.remove"] = _not_a_repo
    assert _run("--part-two", "--json") == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["removed"] is False
    namespace, path = plane.repo["namespace"], plane.repo["path"]
    assert f"Not removed: the repository {namespace} (" in printed.err
    assert f"Remove {namespace} on the dashboard's Repositories page, then delete {path}." in (
        printed.err
    )
    assert Path(path).exists()


def test_keep_leaves_everything_and_says_how_to_remove_the_repository(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plane = CodePlane(fake, monkeypatch, ["fresh", "changed"])
    assert _run("--part-two", "--keep") == 0
    first, copy = (body["namespace"] for body in fake.ops("namespace.register"))
    namespace, path = plane.repo["namespace"], plane.repo["path"]
    assert capsys.readouterr().out.endswith(
        f" Kept: {first}, {copy}, {namespace}. Remove {namespace} on the dashboard's "
        f"Repositories page, then delete {path}.\n"
    )
    assert not fake.ops("erasure.request") and not fake.ops("code.repo.remove")
    assert Path(path).exists()


def test_a_failed_git_command_is_shown_with_what_git_said(tmp_path: Path) -> None:
    (tmp_path / evaluate.FILE).parent.mkdir()
    (tmp_path / evaluate.FILE).touch()  # a checkout already made, but no repository
    with pytest.raises(evaluate.Failed) as failed:
        evaluate._commit(tmp_path, 5)
    assert failed.value.expected == "git add exits 0"
    assert "not a git repository" in failed.value.got


def test_the_first_version_instant_keeps_its_microseconds() -> None:
    at = datetime.fromisoformat(evaluate.written_at(FIRST))
    assert at.microsecond == 883_574 and at.utcoffset() == timedelta(0)
    assert datetime.fromtimestamp(FIRST / 10**9, at.tzinfo) != at  # what a float reads


def test_a_shipped_command_that_fails_is_shown_with_what_it_printed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty_home(monkeypatch, tmp_path)
    run = evaluate.Run(URL, "", "dev", "evaluate-1")
    with pytest.raises(evaluate.Failed) as failed:
        evaluate._shipped(run, "lint", str(tmp_path / "none"))
    assert failed.value.expected == "loom lint exits 0"
    assert failed.value.got.startswith("exit 2: lint")
    with pytest.raises(evaluate.Failed) as named:
        evaluate._shipped(run, "lint", str(tmp_path / "none"), expected="a bundle lint passes")
    assert named.value.expected == "a bundle lint passes"

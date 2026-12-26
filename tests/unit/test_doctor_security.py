"""`loom doctor --security` against a fake server: the exit code of a round, `--last`,
`--remove` and its confirmation, the progress lines of a running round, `--json`, and the
flags that do not go together."""

from __future__ import annotations

import argparse
import io
import json
import sys
from typing import Any

import pytest

from server.cli import _client, doctor, doctor_security
from tests.unit.cli_commands import parsed, session_of
from tests.unit.login_session import empty_home, jwt, sign_in

ROUND = "0123456789abcdef0123456789abcdef"
PASSED = [
    {"check": "forged_token", "result": "pass", "detail": "401 AUTH_INVALID"},
    {"check": "revoked_token", "result": "pass", "detail": "401"},
]


def _args(**flags: Any) -> argparse.Namespace:
    base = {"security": True, "last": False, "remove": False, "yes": False, "json": False}
    given = {"server_url": "https://loom.example.com", "token": None}
    return argparse.Namespace(**{**given, **base, **flags})


# A removal's answer when the erasure it started did not complete.
LEFT = {
    "principal_disabled": True,
    "namespaces_removed": [],
    "erasure_id": "e-1",
    "erasure_status": "failed",
}


def _finished(checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "round_id": ROUND,
        "state": "finished",
        "started_at": "2026-06-01T12:00:00+00:00",
        "ended_at": "2026-06-01T12:00:40+00:00",
        "checks": checks,
    }


class _Server:
    """Answers each route from a list per route; the last answer repeats."""

    def __init__(self, **answers: list[tuple[int, dict[str, Any]]]) -> None:
        self.answers = answers
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, body: dict[str, Any], token: str, timeout: float = 90.0):
        route = url.rsplit("/v1/admin/security_canary.", 1)[1]
        self.posts.append((route, body))
        queue = self.answers[route]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def routes(self) -> list[str]:
        return [route for route, _ in self.posts]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


@pytest.fixture
def server(monkeypatch) -> _Server:
    s = _Server(
        run=[(200, {"round_id": ROUND, "started": True, "timeout_s": 300, "enabled": True})],
        results=[(200, _finished(PASSED))],
        remove=[
            (
                200,
                {
                    "principal_disabled": True,
                    "namespaces_removed": ["loom-canary-a", "loom-canary-b"],
                    "erasure_id": "e-1",
                    "erasure_status": "completed",
                },
            )
        ],
    )
    monkeypatch.setattr(doctor_security, "post_json", s)
    monkeypatch.setattr(doctor_security, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(doctor_security, "time", _Clock())
    return s


def test_one_failing_check_exits_1_and_names_it(server, capsys) -> None:
    failing = {"check": "reader_cannot_write", "result": "fail", "detail": "200"}
    server.answers["results"] = [(200, _finished([*PASSED, failing]))]
    assert doctor._cmd_doctor(_args()) == 1
    assert "canary reader_cannot_write: fail (200)" in capsys.readouterr().out
    assert server.routes() == ["run", "results"]


def test_every_check_passing_exits_0(server, capsys) -> None:
    assert doctor._cmd_doctor(_args()) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "canary forged_token: pass (401 AUTH_INVALID)",
        "canary revoked_token: pass (401)",
    ]


def test_a_check_that_did_not_run_exits_1(server) -> None:
    skipped = {"check": "revoked_token", "result": "not_run", "detail": "timeout"}
    server.answers["results"] = [(200, _finished([PASSED[0], skipped]))]
    assert doctor._cmd_doctor(_args()) == 1


def test_a_round_still_unknown_past_its_deadline_exits_1(server, capsys) -> None:
    server.answers["results"] = [(200, {"round_id": ROUND, "state": "unknown"})]
    assert doctor._cmd_doctor(_args()) == 1
    assert f"round {ROUND}: unknown" in capsys.readouterr().err
    # Read every two seconds until the round's timeout and its grace have passed.
    assert server.routes().count("results") == (300 + doctor_security.GRACE_S) // 2 + 1


def test_a_token_without_platform_admin_exits_1_with_the_sentence(server, capsys) -> None:
    server.answers["run"] = [(403, {"detail": {"code": "AUTH_INSUFFICIENT"}})]
    assert doctor._cmd_doctor(_args()) == 1
    assert doctor_security.NEEDS_ADMIN in capsys.readouterr().err
    assert server.routes() == ["run"]


def test_remove_with_yes_prints_what_it_removed(server, capsys) -> None:
    assert doctor._cmd_doctor(_args(remove=True, yes=True)) == 0
    assert capsys.readouterr().out.splitlines() == [
        "principal sa:loom-canary: disabled",
        "erasure e-1: completed",
        "namespace loom-canary-a: erased and deleted",
        "namespace loom-canary-b: erased and deleted",
    ]
    assert server.routes() == ["remove"]


def test_a_removal_that_disabled_no_principal_names_none_as_the_canarys(server, capsys) -> None:
    # The canary org may hold a member's bot of the canary's name, which stays: never "not
    # found" there.
    server.answers["remove"] = [(200, {"principal_disabled": False, "namespaces_removed": []})]
    assert doctor._cmd_doctor(_args(remove=True, yes=True)) == 0
    assert capsys.readouterr().out.splitlines() == [
        "principal sa:loom-canary: not disabled, as the canary org holds no principal a round made"
    ]


def test_a_removal_whose_erasure_did_not_complete_exits_1_and_says_so(server, capsys) -> None:
    server.answers["remove"] = [(200, dict(LEFT))]
    assert doctor._cmd_doctor(_args(remove=True, yes=True)) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == ["principal sa:loom-canary: disabled", "erasure e-1: failed"]
    # The command that follows the erasure names the server this run was given.
    follow = "`loom erasure status e-1 --server https://loom.example.com` follows it"
    assert follow in err and "erased and deleted" not in out


def test_the_follow_up_names_the_server_a_run_read_from_the_environment(
    server, monkeypatch, tmp_path, capsys
) -> None:
    """Fails when the command that follows the erasure names no server for a run that read
    its server from `LOOM_BASE_URL`, which the shell the line runs in need not hold, or
    when the SDK's `loom erasure status` does not take the line."""
    empty_home(monkeypatch, tmp_path)
    monkeypatch.setenv("LOOM_API_KEY", "t")
    monkeypatch.setenv("LOOM_BASE_URL", "https://loom.example.com")
    monkeypatch.setattr(doctor_security, "connect", _client.connect)
    server.answers["remove"] = [(200, dict(LEFT))]
    assert doctor._cmd_doctor(_args(remove=True, yes=True, server_url=None)) == 1
    line = capsys.readouterr().err.split("`")[1]
    assert session_of(line) == (None, "https://loom.example.com", None)
    assert parsed(line).erasure_id == "e-1"


def test_the_follow_up_names_the_profile_whose_session_signed_the_run(
    server, monkeypatch, tmp_path, capsys
) -> None:
    """Fails when the command names no profile for a run the session of `LOOM_PROFILE`
    signed: a shell without the variable would read the default profile's session."""
    sign_in(empty_home(monkeypatch, tmp_path), work=("https://loom.example.com", "W1"))
    monkeypatch.setenv("LOOM_PROFILE", "work")
    monkeypatch.setattr(doctor_security, "connect", _client.connect)
    server.answers["remove"] = [(200, dict(LEFT))]
    assert doctor._cmd_doctor(_args(remove=True, yes=True, server_url=None)) == 1
    assert session_of(capsys.readouterr().err.split("`")[1]) == (None, None, "work")


def test_the_follow_up_of_a_run_given_a_token_names_no_org_and_no_token(server, capsys) -> None:
    """Fails when the command names the org the run's `--token` signs for: the erasure is
    in the canary org, and `erasure.status` reads it by its id."""
    token = jwt({"sub": "ops", "org": "acme"})
    server.answers["remove"] = [(200, dict(LEFT))]
    assert doctor._cmd_doctor(_args(remove=True, yes=True, token=token)) == 1
    err = capsys.readouterr().err
    assert session_of(err.split("`")[1]) == (None, "https://loom.example.com", None)
    assert token not in err


@pytest.mark.parametrize(("answer", "code", "routes"), [("n\n", 1, []), ("y\n", 0, ["remove"])])
def test_remove_on_a_terminal_asks_once(server, monkeypatch, capsys, answer, code, routes) -> None:
    class _Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _Terminal(answer))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert doctor._cmd_doctor(_args(remove=True)) == code
    assert capsys.readouterr().err.count("[y/N]") == 1
    assert server.routes() == routes


def test_remove_off_a_terminal_without_yes_exits_2(server, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert doctor._cmd_doctor(_args(remove=True)) == 2
    assert doctor_security.NEEDS_YES in capsys.readouterr().err
    assert server.routes() == []


@pytest.mark.parametrize(
    "flags",
    [
        {"yes": True},
        {"last": True, "remove": True},
        {"security": False, "last": True},
    ],
)
def test_flags_that_do_not_go_together_exit_2(server, capsys, flags) -> None:
    assert doctor._cmd_doctor(_args(**flags)) == 2
    assert capsys.readouterr().err.startswith("ERROR: ")
    assert server.routes() == []


def test_last_reads_the_newest_round_and_never_starts_one(server, capsys) -> None:
    assert doctor._cmd_doctor(_args(last=True)) == 0
    assert server.posts == [("results", {"round_id": ""})]
    server.answers["results"] = [(200, {"round_id": "", "state": "unknown"})]
    assert doctor._cmd_doctor(_args(last=True)) == 1
    assert doctor_security.NONE_FINISHED in capsys.readouterr().err
    assert "run" not in server.routes()


def test_a_running_round_prints_progress_on_stderr_only(server, capsys) -> None:
    running = (200, {"round_id": ROUND, "state": "running"})
    # Read at 0, 2, ... 24 s while it runs, finished at 26 s.
    server.answers["results"] = [*[running] * 13, (200, _finished(PASSED))]
    server.answers["run"] = [(200, {"round_id": ROUND, "started": False, "timeout_s": 300})]
    assert doctor._cmd_doctor(_args()) == 0
    captured = capsys.readouterr()
    err = captured.err.splitlines()
    assert err[0] == f"attached to running round {ROUND}"
    assert [line for line in err[1:] if "running" in line] == [
        f"round {ROUND}: running, 10s of at most 360s",
        f"round {ROUND}: running, 20s of at most 360s",
    ]
    assert captured.out.splitlines() == [
        "canary forged_token: pass (401 AUTH_INVALID)",
        "canary revoked_token: pass (401)",
    ]


def test_json_prints_one_object_and_nothing_else(server, capsys) -> None:
    failing = {"check": "mirror_name", "result": "fail", "detail": "200"}
    skipped = {"check": "revoked_token", "result": "not_run", "detail": "timeout"}
    server.answers["results"] = [(200, _finished([PASSED[0], failing, skipped]))]
    assert doctor._cmd_doctor(_args(json=True)) == 1
    shown = json.loads(capsys.readouterr().out)
    assert list(shown) == [
        "round_id",
        "state",
        "started",
        "started_at",
        "ended_at",
        "checks",
        "failed",
        "not_run",
    ]
    assert shown["started"] is True
    assert (shown["failed"], shown["not_run"]) == (["mirror_name"], ["revoked_token"])


def test_json_of_the_last_round_has_no_started_key(server, capsys) -> None:
    assert doctor._cmd_doctor(_args(last=True, json=True)) == 0
    assert "started" not in json.loads(capsys.readouterr().out)


def test_a_route_that_refuses_names_itself_and_the_refusal(server, capsys) -> None:
    refusal = {"detail": {"code": "PRECONDITION_FAILED", "message": "a round is running"}}
    server.answers["run"] = [(409, refusal)]
    assert doctor._cmd_doctor(_args()) == 1
    line = "/v1/admin/security_canary.run → HTTP 409 PRECONDITION_FAILED: a round is running"
    assert line in capsys.readouterr().err


def test_no_answer_from_the_server_exits_1(server, capsys) -> None:
    server.answers["run"] = [(0, {"detail": "connection refused"})]
    assert doctor._cmd_doctor(_args()) == 1
    line = "/v1/admin/security_canary.run → no Loom answer: connection refused"
    assert line in capsys.readouterr().err

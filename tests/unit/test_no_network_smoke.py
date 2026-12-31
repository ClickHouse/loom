"""The no-network check (scripts/gates/no_network_smoke.py) fails where it must: on a
memory or a document a paraphrase does not find first, on a document another embedder
embedded, on an entry the path add did not name by its path, on a first index that ends
in an error or never ends, on a search, a definition or a caller that is not the
fixture's, on a server that does not say its outbound host check is enforced, on a
refused call counted before the check's own, on a webhook that is not refused and on a
Health or a ledger that counts more or less than that one call, and on a process that
is root, kept another group, holds a capability or may gain a privilege. It starts no
server from source whose rows its read of the ledger would not follow, and asks none
but the one it started. It sends a call again only where the server calls the answer
retryable, and its stop reaches a server that leads a session of its own, waits for it
within a bound and names one that survives."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.gates import no_network_smoke as smoke
from server.cli import lite
from server.observability import egress, instance
from server.observability.problems import COMPILER_TIER_SWITCHES
from server.settings import ENDPOINT_SETTINGS, Settings
from tests.unit.clock_fake import ManualClock

URL = "http://127.0.0.1:1"
REFUSAL = json.dumps(
    {
        "detail": f"url refused: {smoke.UNLISTED} is not on the outbound host allowlist "
        "(outbound_hosts_mode=enforce)"
    }
)
TWO_HOSTS = "Calls to 2 unlisted hosts in the last hour; some were refused."
BUSY = {"detail": {"code": "OVERLOADED", "retry_after_s": 5, "retryable": True}}
ENTRY = {"repo": "local/0123456789/fixture", "branch": "main", "namespace": "code-fixture"}
# What the registry answers an add of a checkout it holds.
EXISTS = (422, '{"detail":{"code":"REPO_EXISTS"}}')
# When a run starts, on the check's clock.
START = 1000.0
# What the check asks from its wait before the refused call to its end.
LAST_ASKED = ["health", "ledger", "ops.capabilities", "webhook.register", "health", "ledger"]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The check's clock, which moves only when the check sleeps."""
    clock = ManualClock(t=START)
    monkeypatch.setattr(smoke.time, "time", clock.time)
    monkeypatch.setattr(smoke.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(smoke.time, "sleep", clock.sleep)
    return clock


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> dict[str, Any]:
    """A server and its ClickHouse that answer as the check expects. An op's answer is a
    body, a status and a text, or a list of those for its successive calls. `health` and
    `ledger` are the successive reads of Health's unlisted-host sentences and of the
    ledger's rows; a read of Health that is an exception is not answered, and one that
    is a number is answered with that status. The last of a list is repeated. `asked`
    names each call, and `clickhouse` holds the address the ledger was last read at. A
    case changes one answer."""
    state: dict[str, Any] = {
        "memory.search": {"results": [{"memory_key": "deploys"}, {"memory_key": "harbour"}]},
        "knowledge.add": dict(smoke.EMBEDDER),
        "knowledge.search": {"results": [{"source_uri": "handbook/expenses.md"}]},
        "code.repo.add": ENTRY,
        "code.repos": {"repos": [{"namespace": "code-fixture", "stage": "ready"}]},
        "code.search": {"results": [{"symbol": "/greeting.py::greet"}, {"symbol": "farewell"}]},
        "code.symbol": {"definitions": [{"path": "greeting.py"}]},
        "code.callers": {"edges": [{"from_symbol": "/greeting.py::welcome"}]},
        "ops.capabilities": {"egress": "enforced"},
        "webhook.register": (422, REFUSAL),
        "health": [[], [smoke.ONE_HOST]],
        "ledger": [[], [(smoke.UNLISTED, 1)]],
        "asked": [],
    }

    def read(reads: list[Any]) -> Any:
        return reads.pop(0) if len(reads) > 1 else reads[0]

    def answer(url: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
        if not url.startswith(URL):
            state["asked"].append("ledger")
            state["clickhouse"] = url
            return 200, "".join(f"{host}\t{rows}\n" for host, rows in read(state["ledger"]))
        name = url.removeprefix(f"{URL}/v1/")
        state["asked"].append(name)
        if name == "health":
            counted = read(state["health"])
            if isinstance(counted, BaseException):
                raise counted
            if isinstance(counted, int):
                return counted, json.dumps({"detail": {"code": "BACKEND_UNAVAILABLE"}})
            problems = [{"code": "egress_refused", "message": said} for said in counted]
            return 200, json.dumps({"problems": [{"code": "fake_llm", "message": ""}, *problems]})
        said = state.get(name, {})
        said = read(said) if isinstance(said, list) else said
        return said if isinstance(said, tuple) else (200, json.dumps(said))

    monkeypatch.setattr(smoke, "answer", answer)
    monkeypatch.setenv("LOOM_CH_HOST", "clickhouse.invalid")
    monkeypatch.setenv("LOOM_CH_PORT", "8123")
    return state


def check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher: str = "source", *fence: str
) -> None:
    """`main` against the fixture's server, whose process id is 1: nothing is started
    and no repository is made. `fence` is the flag of a run inside the fence."""

    @contextlib.contextmanager
    def served(*_: Any) -> Iterator[tuple[str, int]]:
        yield URL, 1

    monkeypatch.setattr(smoke, "served", served)
    monkeypatch.setattr(smoke, "fixture", lambda src: src / "fixture")
    work = ["--work", str(tmp_path / "work"), "--models", str(tmp_path)]
    argv = ["no_network_smoke.py", "--server", launcher, *work, *fence]
    monkeypatch.setattr(sys, "argv", argv)
    smoke.main()


def test_a_server_that_answers_as_the_page_says_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    clock: ManualClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    check(monkeypatch, tmp_path)
    assert "PASS no network (source)" in capsys.readouterr().out
    # Health is asked once before the refused call and once after it, each a wait after
    # the step before it, and the ledger beside each.
    assert server["asked"][-len(LAST_ASKED) :] == LAST_ASKED
    assert clock.sleeps == [smoke.HEALTH_READ_S, smoke.HEALTH_READ_S]


def test_the_ledger_is_read_from_the_clickhouse_the_caller_names_since_the_start_of_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any]
) -> None:
    check(monkeypatch, tmp_path)
    asked = urlsplit(server["clickhouse"])
    sent = {name: value for name, (value,) in parse_qs(asked.query).items()}
    assert asked.netloc == "clickhouse.invalid:8123"
    # The start is a bound parameter of the statement, which counts each host's rows.
    assert sent.pop("param_since") == str(int(START))
    statement = sent.pop("query")
    assert "{since:UInt32}" in statement and "count()" in statement
    # With no variable for them, the user and the password are the server's defaults.
    fields = Settings.model_fields
    assert sent == {"user": fields["ch_user"].default, "password": fields["ch_password"].default}


def test_loom_lite_is_checked_without_the_ledger_and_without_a_clickhouse_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any]
) -> None:
    monkeypatch.delenv("LOOM_CH_HOST")
    monkeypatch.delenv("LOOM_CH_PORT")
    # Loom Lite gets no `LOOM_CH_*` of the caller's and its ledger is not read: a
    # variable that read would not follow is no refusal there.
    monkeypatch.setenv("LOOM_CH_DATABASE", "other")
    check(monkeypatch, tmp_path, "lite")
    last = [name for name in LAST_ASKED if name != "ledger"]
    assert server["asked"][-len(last) :] == last
    assert "ledger" not in server["asked"]


@pytest.mark.parametrize("missing", ["LOOM_CH_HOST", "LOOM_CH_PORT"])
def test_a_server_from_source_is_not_started_without_its_clickhouse_address(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    """The server's default address is another ClickHouse than the caller meant."""
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit) as stopped:
        check(monkeypatch, tmp_path)
    assert stopped.value.code == 2
    said = capsys.readouterr().err
    assert said.startswith("usage: ") and "needs LOOM_CH_HOST and LOOM_CH_PORT" in said
    assert server["asked"] == [] and not (tmp_path / "work").exists()


@pytest.mark.parametrize(
    ("unread", "value"), [("LOOM_CH_DATABASE", "other"), ("LOOM_CH_SECURE", "true")]
)
def test_a_server_from_source_is_not_started_where_the_ledger_read_would_not_follow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    unread: str,
    value: str,
) -> None:
    """The script reads the rows from the database `loom` over http, and the server gets
    every `LOOM_CH_*` of the caller: given another database or TLS it would write where
    that read does not look."""
    monkeypatch.setenv(unread, value)
    with pytest.raises(SystemExit) as stopped:
        check(monkeypatch, tmp_path)
    assert stopped.value.code == 2
    said = capsys.readouterr().err
    assert said.startswith("usage: ") and said.rstrip().endswith(f"over http: unset {unread}")
    assert server["asked"] == [] and not (tmp_path / "work").exists()


@pytest.mark.parametrize(
    ("op", "answered", "said"),
    [
        ("memory.search", {"results": [{"memory_key": "harbour"}]}, "harbour"),
        ("memory.search", {"results": []}, r"\[\]"),
        ("knowledge.add", {"embedding_model": "fake", "embedding_dim": 384}, "embedded with"),
        ("knowledge.add", {"embedding_model": "local", "embedding_dim": 768}, "embedded with"),
        ("knowledge.add", {}, "embedded with"),
        ("knowledge.search", {"results": [{"source_uri": "handbook/parking.md"}]}, "parking"),
        ("code.repo.add", {**ENTRY, "repo": "acme/fixture"}, "acme/fixture"),
        ("code.repo.add", {**ENTRY, "branch": "trunk"}, "trunk"),
        ("code.repo.add", (422, '{"detail":{"code":"SANDBOX_UNAVAILABLE"}}'), "answered 422"),
        # An entry this run did not add, whichever send is refused: the server calls a
        # 5xx of the add retryable only where the add wrote nothing.
        ("code.repo.add", EXISTS, "code.repo.add answered 422"),
        ("code.repo.add", [(503, json.dumps(BUSY)), EXISTS], "code.repo.add answered 422"),
        (
            "code.search",
            {"results": [{"symbol": "/greeting.py::welcome"}, {"symbol": "/greeting.py::greet"}]},
            "/greeting.py::welcome",
        ),
        ("code.symbol", {"definitions": [{"path": "farewell.py"}]}, "farewell.py"),
        ("code.symbol", {"definitions": []}, r"\[\]"),
        ("code.callers", {"edges": [{"from_symbol": "farewell::farewell"}]}, "farewell"),
        ("code.callers", {"edges": []}, r"\[\]"),
        ("ops.capabilities", {"egress": "pending"}, "egress 'pending'"),
        ("ops.capabilities", {}, "egress None"),
        ("webhook.register", (200, '{"webhook":{}}'), "webhook.register answered 200"),
        ("webhook.register", (503, '{"detail":{"code":"OVERLOADED"}}'), "answered 503"),
        (
            "webhook.register",
            (422, REFUSAL.replace(smoke.UNLISTED, "other.example")),
            "webhook.register answered 422",
        ),
    ],
)
def test_the_check_fails_on_one_answer_that_is_not_the_expected_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    op: str,
    answered: Any,
    said: str,
) -> None:
    server[op] = answered
    with pytest.raises(AssertionError, match=said):
        check(monkeypatch, tmp_path)
    # Nothing is asked past the answer that fails the check.
    assert server["asked"][-1] == op


@pytest.mark.parametrize(
    ("reads", "said"),
    [
        ({"health": [[smoke.ONE_HOST]]}, r"Health counts \['Calls to 1 .* before the refused"),
        (
            {"health": [OSError("reset"), [smoke.ONE_HOST]]},
            r"Health counts \['Calls to 1 .* before",
        ),
        ({"health": [OSError("reset")]}, "Health does not answer"),
        ({"health": [503]}, "Health does not answer"),
        ({"ledger": [[(smoke.UNLISTED, 1)]]}, r"the ledger holds \[.*, 1\)\] before the refused"),
        ({"health": [[], [TWO_HOSTS]]}, r"Health counts \['Calls to 2 "),
        ({"health": [[], [smoke.ONE_HOST, TWO_HOSTS]]}, r"Health counts \['Calls to 1 .*, 'Calls"),
        ({"health": [[], []]}, "Health counts no unlisted host"),
        ({"health": [[], OSError("reset")]}, "Health does not answer"),
        (
            {"ledger": [[], [(smoke.UNLISTED, 2)]]},
            r"the ledger holds \[.*, 2\)\] after the refused",
        ),
        ({"ledger": [[], []]}, r"the ledger holds \[\] after the refused call"),
        (
            {"ledger": [[], [(smoke.UNLISTED, 1), ("other.example", 1)]]},
            r"the ledger holds \[.*other.example.*\] after the refused call",
        ),
    ],
    ids=[
        "a host counted before",
        "a host counted before, after a read that failed",
        "no Health before",
        "a 503 from Health before",
        "a row before",
        "two hosts after",
        "two sentences after",
        "none counted after",
        "no Health after",
        "two rows after",
        "no row after",
        "another host's row after",
    ],
)
def test_the_check_fails_unless_its_own_refused_call_is_the_one_counted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    clock: ManualClock,
    reads: dict[str, list[Any]],
    said: str,
) -> None:
    """A sender of Loom refused on the same host leaves the same one host: only a count
    of none before the check's call, and one row after it, tell the two apart."""
    server.update(reads)
    with pytest.raises(AssertionError, match=said):
        check(monkeypatch, tmp_path)
    assert sum(clock.sleeps) <= 2 * smoke.HEALTH_READ_S + smoke.HEALTH_WAIT_S + smoke.POLL_S


def test_health_is_asked_again_before_the_refused_call_while_it_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any], clock: ManualClock
) -> None:
    """A reset connection and a 503 are no count: the first answer decides."""
    server["health"] = [OSError("reset"), 503, [], [smoke.ONE_HOST]]
    check(monkeypatch, tmp_path)
    assert clock.sleeps == [smoke.HEALTH_READ_S, *[smoke.POLL_S] * 2, smoke.HEALTH_READ_S]


def test_health_is_asked_again_after_the_refused_call_while_it_counts_none_or_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any], clock: ManualClock
) -> None:
    """A read of the rows made before the refusal's row landed is kept a minute."""
    server["health"] = [[], [], OSError("reset"), [], [smoke.ONE_HOST]]
    check(monkeypatch, tmp_path)
    assert clock.sleeps == [smoke.HEALTH_READ_S, smoke.HEALTH_READ_S, *[smoke.POLL_S] * 3]


def test_a_first_index_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any], clock: ManualClock
) -> None:
    indexing = {"repos": [{"namespace": "code-fixture", "stage": "indexing"}]}
    server["code.repos"] = [{"repos": []}, indexing, server["code.repos"]]
    check(monkeypatch, tmp_path)
    assert clock.sleeps == [smoke.POLL_S, smoke.POLL_S, smoke.HEALTH_READ_S, smoke.HEALTH_READ_S]


def test_a_first_index_that_ends_in_an_error_fails_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any], clock: ManualClock
) -> None:
    error = {"namespace": "code-fixture", "stage": "error", "stage_detail": "no clone"}
    server["code.repos"] = {"repos": [error]}
    with pytest.raises(AssertionError, match="no first index of code-fixture: error no clone"):
        check(monkeypatch, tmp_path)
    assert clock.sleeps == [] and server["asked"][-1] == "code.repos"


@pytest.mark.parametrize(
    ("listed", "stage"),
    [
        ([{"namespace": "code-fixture", "stage": "indexing"}], "indexing"),
        ([{"namespace": "code-other", "stage": "ready"}], "not listed"),
        ([], "not listed"),
    ],
    ids=["still indexing", "another entry ready", "no entry"],
)
def test_a_first_index_that_never_ends_fails_at_its_bound(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    clock: ManualClock,
    listed: list[dict[str, str]],
    stage: str,
) -> None:
    server["code.repos"] = {"repos": listed}
    with pytest.raises(AssertionError, match=f"no first index of code-fixture: {stage}"):
        check(monkeypatch, tmp_path)
    assert smoke.INDEX_WAIT_S <= sum(clock.sleeps) <= smoke.INDEX_WAIT_S + smoke.POLL_S


def sent(monkeypatch: pytest.MonkeyPatch, answers: list[tuple[int, Any]]) -> list[int]:
    """The statuses `op` was answered, one for each send, from the head of `answers`."""
    statuses: list[int] = []

    def answer(url: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
        status, said = answers.pop(0)
        statuses.append(status)
        return status, said if isinstance(said, str) else json.dumps(said)

    monkeypatch.setattr(smoke, "answer", answer)
    return statuses


@pytest.mark.parametrize("status", [503, 504])
def test_op_sends_again_what_the_server_calls_retryable(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, status: int
) -> None:
    unnamed_wait = {"detail": {"retryable": True}}
    statuses = sent(monkeypatch, [(status, BUSY), (status, unnamed_wait), (200, {"ok": 1})])
    assert smoke.op(URL, "memory.set") == {"ok": 1}
    assert statuses == [status, status, 200]
    # The wait the answer names, and the check's own where it names none.
    assert clock.sleeps == [5, smoke.POLL_S]


def test_op_stops_at_its_last_send(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> None:
    statuses = sent(monkeypatch, [(503, BUSY)] * (smoke.SENDS + 3))
    with pytest.raises(AssertionError, match="memory.set answered 503"):
        smoke.op(URL, "memory.set")
    assert len(statuses) == smoke.SENDS == 5
    assert clock.sleeps == [5] * (smoke.SENDS - 1)


@pytest.mark.parametrize(
    ("status", "said"),
    [
        (503, {"detail": {"code": "OVERLOADED", "retryable": False}}),
        (500, {"detail": {"code": "INTERNAL"}}),
        (503, {"detail": {"code": "OVERLOADED", "retryable": "true"}}),
        (503, {"detail": "the store is down"}),
        (503, "<html>busy</html>"),
        (503, [1]),
        (422, {"detail": {"code": "BAD_REPO", "retryable": True}}),
    ],
    ids=["not retryable", "unnamed", "a word", "a text detail", "not JSON", "a list", "no 5xx"],
)
def test_op_fails_at_once_on_an_answer_the_server_does_not_call_retryable(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, status: int, said: Any
) -> None:
    statuses = sent(monkeypatch, [(status, said), (200, {})])
    with pytest.raises(AssertionError, match=f"code.repo.add answered {status}"):
        smoke.op(URL, "code.repo.add")
    assert statuses == [status] and clock.sleeps == []


def test_the_refused_call_is_sent_again_while_the_server_calls_its_answer_retryable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any], clock: ManualClock
) -> None:
    """A webhook the host check refuses is answered 422 at once: a send answered 5xx was
    not refused and wrote no row, so the send after it writes the one row."""
    server["webhook.register"] = [(503, json.dumps(BUSY)), (422, REFUSAL)]
    check(monkeypatch, tmp_path)
    assert server["asked"].count("webhook.register") == 2
    # The wait the 503 names, between the two waits before a read of Health.
    assert clock.sleeps == [smoke.HEALTH_READ_S, 5, smoke.HEALTH_READ_S]


def test_a_path_add_the_server_calls_retryable_is_sent_again_and_is_the_first_add(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The add is not idempotent, and the server calls its 5xx retryable only where it
    was raised before any write (`handler_failure_detail`): the send after it adds the
    entry and answers it."""
    server["code.repo.add"] = [(503, json.dumps(BUSY)), (200, json.dumps(ENTRY))]
    check(monkeypatch, tmp_path)
    assert server["asked"].count("code.repo.add") == 2
    assert f"added {ENTRY['repo']} on main as code-fixture" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("fence", "read"),
    [(("--fence-gid", "1001"), [(1001, os.getpid()), (1001, 1)]), ((), [])],
    ids=["inside the fence", "outside it, the flag left out"],
)
def test_a_run_inside_the_fence_reads_the_status_of_its_own_process_and_of_the_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server: dict[str, Any],
    fence: tuple[str, ...],
    read: list[tuple[int, int]],
) -> None:
    statuses: list[tuple[int, int]] = []
    monkeypatch.setattr(smoke, "in_group", lambda gid, pid: statuses.append((gid, pid)))
    check(monkeypatch, tmp_path, "source", *fence)
    assert statuses == read


@pytest.mark.parametrize("outside", [os.getpid(), 1], ids=["the script", "the server"])
def test_a_process_outside_the_fence_fails_the_check_before_anything_is_started_or_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: dict[str, Any], outside: int
) -> None:
    def in_group(gid: int, pid: int) -> None:
        assert pid != outside, f"process {pid} is outside the fence"

    monkeypatch.setattr(smoke, "in_group", in_group)
    with pytest.raises(AssertionError, match=f"process {outside} is outside the fence"):
        check(monkeypatch, tmp_path, "source", "--fence-gid", "1001")
    # The script's own process is read before the run makes its directory, the server's
    # before the first write.
    assert (tmp_path / "work").exists() == (outside == 1)
    assert server["asked"] == []


# The status of a process as `no_network_fence.sh run` starts one, as user 7 in group
# 1001.
STATUS = (
    "Name:\tpython\nUid:\t{uids}\nGid:\t{gids}\nGroups:\t{groups} \n"
    "CapPrm:\t{caps}\nNoNewPrivs:\t{privs}\n"
)
FENCED = {
    "uids": "7\t7\t7\t7",
    "gids": "1001\t1001\t1001\t1001",
    "groups": "",
    "caps": "0000000000000000",
    "privs": "1",
}


@pytest.mark.parametrize(
    ("changed", "line"),
    [
        ({}, ""),
        ({"groups": "1001"}, ""),
        ({"uids": "0\t0\t0\t0"}, "Uid"),
        ({"uids": "7\t0\t7\t7"}, "Uid"),
        ({"uids": "7\t7\t0\t7"}, "Uid"),
        ({"gids": "1000\t1001\t1001\t1001"}, "Gid"),
        ({"gids": "1001\t1000\t1001\t1001"}, "Gid"),
        ({"gids": "1001\t1001\t1000\t1001"}, "Gid"),
        ({"gids": "1001\t1001\t1001\t1000"}, "Gid"),
        ({"groups": "118"}, "Groups"),
        ({"groups": "118 1001"}, "Groups"),
        ({"caps": "0000000000000040"}, "CapPrm"),
        ({"privs": "0"}, "NoNewPrivs"),
    ],
    ids=[
        "no other group",
        "the fenced group listed",
        "root",
        "root in effect",
        "root to take back",
        "real",
        "effective",
        "saved",
        "file system",
        "another group",
        "another group beside the fenced one",
        "the capability to change its group",
        "a privilege to gain",
    ],
)
def test_a_process_is_fenced_only_as_no_root_in_the_one_group_with_no_privilege(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changed: dict[str, str], line: str
) -> None:
    """Root, and a process that holds the capability, changes its group; one that kept
    another saved user or group could take it back; one with another group opens what
    that group may; and one without `no_new_privs` leaves the group through a setuid
    program. The failure names the status line that says so."""
    status = tmp_path / "status"
    status.write_text(STATUS.format(**{**FENCED, **changed}))
    monkeypatch.setattr(smoke, "Path", lambda path: status if path == "/proc/42/status" else None)
    if not line:
        smoke.in_group(1001, 42)
        return
    said = rf"process 42 is outside the fence: the {line} line of its status holds \[.+\], where"
    with pytest.raises(AssertionError, match=said):
        smoke.in_group(1001, 42)


class _Started:
    """A started server that ends once its process group is killed, unless it
    `survives`. `steps` holds what the stop did to it, in order."""

    pid = 4242
    returncode: int | None = None
    survives = False

    def __init__(self) -> None:
        self.steps: list[tuple[str, float | None]] = []

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.steps.append(("asked", None))

    def wait(self, timeout: float | None = None) -> int:
        self.steps.append(("waited", timeout))
        ended = self.returncode is not None or ("killed", self.pid) in self.steps
        if self.survives or not ended:
            raise subprocess.TimeoutExpired("server", timeout or 0)
        return -9 if self.returncode is None else self.returncode

    def stopped(self, groups: set[int]) -> None:
        """The server was asked to stop and waited for, for `STOP_WAIT_S`; then each of
        `groups` was killed once; then it was waited for again, for `STOP_WAIT_S`. The
        stop did nothing else. The first wait is what Loom Lite's supervisor needs to
        stop its own children; the second is over at once for a killed process."""
        waited = ("waited", smoke.STOP_WAIT_S)
        assert self.steps[:2] == [("asked", None), waited]
        assert sorted(self.steps[2:-1]) == sorted(("killed", group) for group in groups)
        assert self.steps[-1] == waited


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> _Started:
    """The server `served` starts. Its own group is there to kill; any other is already
    gone, which is no error."""
    process = _Started()

    def killpg(leader: int, _: int) -> None:
        process.steps.append(("killed", leader))
        if leader != process.pid:
            raise ProcessLookupError

    monkeypatch.setattr(smoke.subprocess, "Popen", lambda *_, **__: process)
    monkeypatch.setattr(smoke.os, "killpg", killpg)
    return process


@pytest.mark.parametrize(
    ("server_pid", "groups"),
    [(4242, {4242}), (777, {777, 4242})],
    ids=["a server from source", "Loom Lite"],
)
def test_the_stop_kills_the_group_of_the_started_process_and_of_the_server_it_names(
    tmp_path: Path, started: _Started, server_pid: int, groups: set[int]
) -> None:
    """Loom Lite's server leads a session of its own: its supervisor's group does not
    hold it, so the stop kills it by the process id the ready file gave."""
    launch = smoke.Launch(["server"], {}, lambda _: (URL, server_pid))
    with smoke.served(launch, tmp_path, tmp_path) as found:
        assert found == (URL, server_pid)
        assert started.steps == []
    started.stopped(groups)


def test_a_server_that_ends_before_it_serves_fails_and_is_stopped(
    tmp_path: Path, started: _Started
) -> None:
    started.returncode = 1
    launch = smoke.Launch(["server"], {}, lambda _: None)
    with pytest.raises(AssertionError, match="the server exited with 1"):
        smoke.served(launch, tmp_path, tmp_path).__enter__()
    started.stopped({started.pid})


def test_a_server_that_never_serves_fails_at_its_bound_and_is_stopped(
    tmp_path: Path, clock: ManualClock, started: _Started
) -> None:
    launch = smoke.Launch(["server"], {}, lambda _: None)
    with pytest.raises(AssertionError, match=f"no server after {smoke.START_WAIT_S} s"):
        smoke.served(launch, tmp_path, tmp_path).__enter__()
    assert smoke.START_WAIT_S <= sum(clock.sleeps) <= smoke.START_WAIT_S + smoke.POLL_S
    started.stopped({started.pid})


def _health(pid: int) -> dict[str, tuple[Any, bool]]:
    """What answers on the launcher's port, and whether that is the server it started as
    process `pid`: this process, so that Health's `instance` is what a server writes."""
    own = instance.instance_id()
    host = own.rpartition(":")[0]
    return {
        "the started process": ((200, {"instance": own}), True),
        "another process": ((200, {"instance": f"{host}:{pid + 1}"}), False),
        "a longer process id": ((200, {"instance": f"{host}:1{pid}"}), False),
        "no instance": ((200, {"status": "ok"}), False),
        "not ready": ((503, {"instance": own}), False),
        "not JSON": ((200, "<html>another service</html>"), False),
        "a list": ((200, [1]), False),
        "nothing listens": (ConnectionRefusedError(), False),
        "no HTTP": (http.client.BadStatusLine("SSH-2.0-OpenSSH"), False),
    }


@pytest.mark.parametrize("case", list(_health(os.getpid())))
def test_a_server_from_source_serves_once_health_answers_from_the_started_process(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The port is picked while it is free and bound when the start ends, so another
    server can take it in between. Its Health names another process: the check must not
    take it for its own. The launcher holds the rule Loom Lite's does (`_is_process`)."""
    started = _Started()
    started.pid = os.getpid()
    answered, serves = _health(started.pid)[case]
    asked: list[str] = []

    def answer(url: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
        asked.append(url)
        if isinstance(answered, BaseException):
            raise answered
        status, said = answered
        return status, said if isinstance(said, str) else json.dumps(said)

    monkeypatch.setattr(smoke, "answer", answer)
    launch = smoke.source()
    url = f"http://127.0.0.1:{launch.command[-1]}"
    found = launch.serving(started)
    assert asked == [f"{url}/v1/health"]
    assert found == ((url, started.pid) if serves else None)
    # Where Health answers 200 with a body, the two launchers agree on whose it is.
    if not isinstance(answered, BaseException) and answered[0] == 200:
        if isinstance(answered[1], dict):
            assert serves is lite._is_process(answered[1], started.pid)


def test_a_server_from_source_is_one_process_on_the_port_the_launcher_asks() -> None:
    """uvicorn reads `WEB_CONCURRENCY` where `--workers` is not given, and the check
    keeps the caller's environment but its `LOOM_*`: with more than one worker Health
    answers from a worker, never from the started process."""
    command = smoke.source().command
    assert command[-6:-1] == ["--workers", "1", "--host", "127.0.0.1", "--port"]
    assert command[-1].isdigit()


@pytest.mark.parametrize("fails", [False, True], ids=["a check that passed", "one that failed"])
def test_a_server_that_survives_the_kill_is_named_and_the_outcome_stays_the_checks(
    tmp_path: Path, started: _Started, capsys: pytest.CaptureFixture[str], fails: bool
) -> None:
    """The wait after the kill is bounded too, and its end is no failure of its own: a
    check that passed passes, and one that failed fails with its own assertion."""
    started.survives = True
    launch = smoke.Launch(["server"], {}, lambda _: (URL, started.pid))

    def checked() -> None:
        with smoke.served(launch, tmp_path, tmp_path):
            assert not fails, "the check's own failure"

    if fails:
        with pytest.raises(AssertionError, match="the check's own failure"):
            checked()
    else:
        checked()
    started.stopped({started.pid})
    left = f"process {started.pid} had not ended {smoke.STOP_WAIT_S} s after it was killed"
    assert left in capsys.readouterr().err


def test_the_waits_and_the_one_row_rest_on_the_intervals_of_the_server() -> None:
    """Health keeps its read of the rows `_HEALTH_TTL_S`: an answer later than that after
    a step comes from a read made after it, and a read made before a row landed is gone
    within the time the script asks again. A process records a host once every
    `_RECORD_EVERY_S`, a minute: one refused call, one row. Loom Lite's supervisor kills
    its children `_STOP_S` after it is asked to stop: the stop waits longer than that
    before it kills the supervisor."""
    assert smoke.HEALTH_READ_S > egress._HEALTH_TTL_S
    assert smoke.HEALTH_WAIT_S > egress._HEALTH_TTL_S
    assert egress._RECORD_EVERY_S == 60
    assert smoke.STOP_WAIT_S > lite._STOP_S


def test_a_server_from_source_runs_no_compiler_tier() -> None:
    """The page says the tiers are off in the job. Each switch is on unless it is set, so
    a tier the server gains would run there until `SOURCE_SETTINGS` names it."""
    off = {name for name, value in smoke.SOURCE_SETTINGS.items() if value == "false"}
    assert {f"LOOM_{switch.upper()}" for switch in COMPILER_TIER_SWITCHES} <= off


def test_the_refused_host_is_the_default_of_an_endpoint_setting() -> None:
    """The implicit listing reads `ENDPOINT_SETTINGS`: the host of one is listed while the
    listing is on, so its refusal shows the listing is off. A default that moves to
    another host fails here, and the check's host moves with it."""
    assert "openai_base_url" in ENDPOINT_SETTINGS
    assert urlsplit(Settings.model_fields["openai_base_url"].default).hostname == smoke.UNLISTED


def test_the_check_starts_its_server_under_the_four_lines_the_page_gives() -> None:
    page = (smoke.ROOT / "docs/operations/run-with-no-network.md").read_text()
    _, _, after = page.partition("Four lines go in the startup settings of every Loom process:")
    block = after.split("```dotenv\n", 1)[1].split("```", 1)[0]
    lines = dict(line.split("=", 1) for line in block.split())
    assert len(lines) == 4
    assert lines.items() <= smoke.SETTINGS.items()
    # The one line the check adds is no setting of the page: a short pass interval.
    assert set(smoke.SETTINGS) - set(lines) == {"LOOM_CODE_INGEST_INTERVAL_SECONDS"}


def test_a_server_gets_the_settings_and_no_other_loom_variable_of_the_caller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A variable of the caller's would change what the check shows: an allowlist entry,
    another embedder."""
    for name in [name for name in os.environ if name.startswith("LOOM_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("LOOM_OUTBOUND_HOSTS_ALLOWLIST", smoke.UNLISTED)
    monkeypatch.setenv("LOOM_EMBEDDING_MODEL", "fake")
    monkeypatch.setenv("LOOM_CH_HOST", "127.0.0.1")
    monkeypatch.setenv("LOOM_CH_PORT", "8443")
    monkeypatch.setenv("PATH", "/usr/bin")
    work, models = tmp_path / "work", tmp_path / "models"
    directories = {
        "LOOM_LOCAL_EMBEDDING_MODEL_DIR": str(models),
        "LOOM_CODE_LOCAL_ROOTS": str(work / "src"),
    }

    def loom(launch: smoke.Launch) -> dict[str, str]:
        env = smoke.environment(launch, work, models)
        assert env["PATH"] == "/usr/bin"
        return {name: value for name, value in env.items() if name.startswith("LOOM_")}

    # Over http, as the read of the rows is: a server left to its port takes TLS on 8443.
    clickhouse = {"LOOM_CH_HOST": "127.0.0.1", "LOOM_CH_PORT": "8443", "LOOM_CH_SECURE": "false"}
    assert loom(smoke.source()) == {
        **smoke.SETTINGS,
        **smoke.SOURCE_SETTINGS,
        **directories,
        **clickhouse,
    }
    assert loom(smoke.lite(tmp_path / "ready")) == {**smoke.SETTINGS, **directories}

"""`loom session` (the Python SDK's command): what it prints for a receipt, which session
it takes when none is named, what it sends, and when it exits 1 or 2.

The server is an `httpx.MockTransport` that lists the sessions given, newest first, by the
repository, branch and limit asked, and answers a receipt from the pages given. The
receipt is the served shape (`SessionReceiptOutput` reads it)."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_session, session_words

from server.cli.login import SDK_COMMANDS
from server.code.domain.clients import CLIENT_IDS
from server.core.recall_labels import RECALL_TRIGGERS
from server.insights.api.models_session import SessionListOutput, SessionReceiptOutput
from server.insights.domain import session_receipt as receipt
from tests.unit.git_repo import git
from tests.unit.test_agent_use_words import _STRING_ENTRY, _block
from tests.unit.test_cli_curator import _wired

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/session_receipt"
RECEIPT: dict[str, Any] = json.loads((FIXTURES / "receipt.json").read_text())
CENTS: list[dict[str, Any]] = json.loads((FIXTURES / "cents.json").read_text())
SID = RECEIPT["session_id"]
SAMPLE = """\
Session 7f3a… · Claude Code · 2h 14m · org/app @ feat/oauth
Cost                       USD   input   output    embed
  Agent model             4.12    1.2M      38k        -
  Loom requests           0.01     41k        -       9k
  Loom background         0.03     88k       6k      12k   estimate
  Total                   4.16    1.3M      44k      21k   partial: subagents are not counted
Memory served: 9 in 5 reads · used 3 · likely used 1 · misled 0 · no signal 5
  10:02  session start    4   acme/ch-port, acme/deploy-freeze …
  10:41  topic changed    2   acme/oauth-retry (used), acme/token-ttl
  11:05  error            1   acme/ch-port (likely used)
  11:20  file             1   acme/auth-owner (used)
  11:52  agent's search   1   acme/retry-limits (used)
Silent 12 times: 9 on the same topic, 2 with no confident match, 1 past the limit
"""
NOTHING = {
    **RECEIPT,
    "client": "",
    "repo": "",
    "branch": "",
    "first_ts": None,
    "last_ts": None,
    "own": False,
    "empty_reason": "no_such_session",
    "cost": None,
    "reads": None,
    "totals": None,
    "silent": {"total": 0, "by_reason": {}},
    "silent_known": False,
    "coverage": None,
}


def _session(session_id: str, branch: str, **fields: Any) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "client": "claude-code",
        "own": True,
        "first_ts": "2026-12-22T08:00:00.000Z",
        "last_ts": "2026-12-22T10:16:40.000Z",
        "repo": "acme/app",
        "branch": branch,
        "memories_served": 9,
        **fields,
    }


class _Server:
    """Lists `sessions` (newest first) and answers the receipts of `pages` in turn, the
    last one again once they are spent. `calls` holds each op with the body sent."""

    def __init__(self, *pages: dict[str, Any], sessions: Sequence[dict[str, Any]] = ()) -> None:
        self.pages, self.sessions = list(pages), list(sessions)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op, body = request.url.path.removeprefix("/v1/"), json.loads(request.content)
        self.calls.append((op, body))
        if op == "session.list":
            on = body.get("branch")
            found = [s for s in self.sessions if not on or s["branch"] == on]
            page = found[: body["limit"]]
            more = "next" if len(found) > len(page) else ""
            return httpx.Response(200, json={"sessions": page, "next_cursor": more})
        assert op == "session.receipt", op
        answer = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        return httpx.Response(200, json=answer)

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [body for called, body in self.calls if called == op]


@pytest.fixture(autouse=True)
def two_hours_east(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The local zone of every test, so a time printed in UTC is a wrong one."""
    with monkeypatch.context() as patched:
        patched.setenv("TZ", "EET-2")
        time.tzset()
        yield
    time.tzset()


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[Any], Any]:
    return lambda server: _wired(monkeypatch, tmp_path, server)


@pytest.fixture
def checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The working directory: a checkout of acme/app on feat/oauth."""
    repo = tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "feat/oauth")
    git(repo, "remote", "add", "origin", "https://ci:made-up@github.com/acme/app.git")
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    monkeypatch.chdir(repo)
    return repo


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["session", *argv, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _with(**fields: Any) -> dict[str, Any]:
    return copy.deepcopy(RECEIPT) | fields


def test_the_command_is_registered_right_before_runs() -> None:
    families = [name for name, _ in cli.FAMILIES]
    listed = list(SDK_COMMANDS)
    assert families.index("session") == families.index("runs") - 1
    assert listed.index("session") == listed.index("runs") - 1
    assert len(SDK_COMMANDS["session"]) <= 200


def test_every_code_of_the_server_has_words() -> None:
    assert dict(session_words.CLIENT_LABELS) == dict(_STRING_ENTRY.findall(_block("CLIENT_LABELS")))
    assert tuple(session_words.CLIENT_LABELS) == CLIENT_IDS
    assert set(session_words.TRIGGER_WORDS) == {*RECALL_TRIGGERS, "agent_search", "unknown"}
    assert {"reads", "memories", *session_words.OUTCOME_WORDS} == set(
        receipt.ReadTotals.model_fields
    )
    assert tuple(session_words.PARTIAL_WORDS) == (
        receipt.NO_AGENT_TURNS,
        receipt.STARTS_BEFORE,
        receipt.SESSION_OPEN,
        receipt.SUBAGENTS_NOT_COUNTED,
        receipt.SHARED_CONNECTION,
        receipt.UNPRICED_MODEL,
    )


def test_show_prints_the_sample(wired, capsys) -> None:
    SessionReceiptOutput.model_validate(RECEIPT)
    server = wired(_Server(RECEIPT))
    assert _run(capsys, "show", SID) == (0, SAMPLE, "")
    ((op, body),) = server.calls
    assert (op, body["session_id"], body["include"], body["limit"]) == (
        "session.receipt",
        SID,
        ["cost", "reads"],
        1000,
    )
    assert "since_hours" not in body
    assert SAMPLE in (ROOT / "docs/features/observability/cost-and-usage.md").read_text()


def test_one_part_is_asked_and_printed_alone(wired, capsys) -> None:
    head, *rest = SAMPLE.splitlines(keepends=True)
    server = wired(_Server(_with(reads=None, totals=None), _with(cost=None)))
    assert _run(capsys, "show", SID, "--cost") == (0, head + "".join(rest[:5]), "")
    assert _run(capsys, "show", SID, "--memory") == (0, head + "".join(rest[5:]), "")
    assert [body["include"] for body in server.sent("session.receipt")] == [["cost"], ["reads"]]


def test_rows_add_up_to_the_heading() -> None:
    for case in CENTS:
        cents, total = session_words.display_cents(case["usd"])
        assert (cents, total) == (case["cents"], case["total"]), case["usd"]
        assert sum(cents) == total
    assert [session_words.dollars(*of) for of in ((0.004, 0), (0.0, 0), (1.5, 150))] == [
        "under 0.01",
        "0.00",
        "1.50",
    ]
    counts = (0, 412, 999, 38_400, 999_499, 999_500, 1_249_999, 123_400_000)
    assert [session_words.compact(n) for n in counts] == [
        "-", "412", "999", "38k", "999k", "1.0M", "1.2M", "123.4M",
    ]  # fmt: skip


def test_no_turns_prints_no_total() -> None:
    cost = RECEIPT["cost"] | {
        "agent_model": None,
        "total": None,
        "partial": ["no_agent_turns", "unpriced_model"],
    }
    assert cli_session.render(_with(cost=cost), memory=False).splitlines()[1:] == [
        "Cost                       USD   input   output    embed",
        "  Agent model     not reported",
        "  Loom requests           0.01     41k        -       9k",
        "  Loom background         0.03     88k       6k      12k   estimate",
        "  partial: the client reports no turns, a model has no price",
    ]


def test_a_part_that_was_not_read_says_so_and_leaves_the_other() -> None:
    lines = SAMPLE.splitlines()
    assert cli_session.render(_with(cost=None)).splitlines() == [
        lines[0],
        "Cost could not be read.",
        *lines[6:],
    ]
    assert cli_session.render(_with(reads=None, totals=None)).splitlines() == [
        *lines[:6],
        "Memory steps could not be read.",
        lines[-1],
    ]


@pytest.mark.parametrize(
    ("coverage", "said"),
    [
        ({}, session_words.NOTHING_SERVED),
        ({"receipts_on": False}, session_words.RECEIPTS_OFF),
        (
            {"kept_since": "2026-11-12T23:30:00.000Z"},
            "Memory reads before 12 November are no longer kept.",
        ),
        ({"starts_before": True}, session_words.STARTS_BEFORE),
        ({"truncated": True}, session_words.TRUNCATED),
    ],
)
def test_no_read_is_said_only_of_a_session_read_whole(coverage: dict[str, Any], said: str) -> None:
    bare = {"reads": 0, "memories": 0, "used": 0, "likely_used": 0, "misled": 0, "no_signal": 0}
    held = RECEIPT["coverage"] | coverage
    answer = _with(reads=[], totals=bare, coverage=held, silent_known=False)
    assert cli_session.render(answer, cost=False).splitlines()[1:] == [said]
    served = cli_session.render(_with(coverage=held), cost=False).splitlines()
    assert (said in served) is bool(coverage)


@pytest.mark.parametrize("client", ["codex", ""])
def test_a_client_whose_calls_name_no_session_is_not_said_to_have_been_served_none(
    client: str,
) -> None:
    answer = _with(client=client, silent_known=False)
    _, first, second, *_ = cli_session.render(answer, cost=False).splitlines()
    assert first == session_words.SESSIONLESS
    assert second.startswith("Memory served: 9 in 5 reads")
    bare = answer | {"reads": []}
    assert cli_session.render(bare, cost=False).splitlines()[1:] == [session_words.SESSIONLESS]


def test_a_cut_receipt_says_so_above_the_cost_too() -> None:
    cut = _with(coverage=RECEIPT["coverage"] | {"truncated": True})
    head, *rest = SAMPLE.splitlines()
    assert cli_session.render(cut).splitlines() == [head, session_words.TRUNCATED, *rest]
    cost = cli_session.render(cut, memory=False).splitlines()
    assert cost == [head, session_words.TRUNCATED, *rest[:5]]


def test_the_silent_parts_add_up_and_a_running_session_has_none() -> None:
    silent = {"total": 13, "by_reason": {"new_reason": 3, "other_new": 1, "paused": 1, "asked": 8}}
    last = cli_session.render(_with(silent=silent), cost=False).splitlines()[-1]
    assert last == "Silent 13 times: 8 after 8 lookups, 4 for another reason, 1 during a pause"
    running = cli_session.render(_with(running=True), cost=False).splitlines()
    assert running[-1] == session_words.SILENT_RUNNING


def test_a_session_of_two_days_names_the_day_and_a_new_trigger_reads_not_recorded() -> None:
    answer = _with(last_ts="2026-12-22T22:30:00.000Z")  # after midnight, two hours east
    answer["reads"][1]["trigger"] = "new_trigger"
    lines = cli_session.render(answer, cost=False).splitlines()
    assert lines[0].split(" · ")[2] == "14h 27m"
    assert lines[2:4] == [
        "  12-22 10:02  session start    4   acme/ch-port, acme/deploy-freeze …",
        "  12-22 10:41  not recorded     2   acme/oauth-retry (used), acme/token-ttl",
    ]


def test_a_key_with_an_escape_prints_escaped() -> None:
    answer = _with(branch="b\x1b[2J", client="new\nclient")
    answer["reads"][0]["items"][0] |= {"memory_key": "a\x1b[31m", "misled": True}
    text = cli_session.render(answer)
    assert "\x1b" not in text and "org/app @ b\\x1b[2J" in text and "new\\nclient" in text
    assert "a\\x1b[31m (misled), acme/deploy-freeze …" in text


def test_the_checkouts_branch_comes_first(checkout, wired, capsys) -> None:
    others = [_session(f"other-{n}", "main") for n in range(25)]
    server = wired(_Server(RECEIPT, sessions=[*others, _session("mine", "feat/oauth")]))
    assert _run(capsys, "show") == (0, SAMPLE, "")
    assert server.sent("session.receipt")[0]["session_id"] == "mine"
    (asked,) = server.sent("session.list")
    # The remote's login is no part of the name sent.
    assert (asked["repo"], asked["branch"], asked["limit"]) == (
        "github.com/acme/app",
        "feat/oauth",
        1,
    )
    # The caller's own sessions anywhere: no namespace is named.
    assert "namespace" not in asked


@pytest.mark.parametrize("detached", [False, True])
def test_with_no_session_on_the_branch_the_latest_is_taken(
    checkout, wired, capsys, detached: bool
) -> None:
    if detached:
        git(checkout, "checkout", "-q", "--detach")
    server = wired(_Server(RECEIPT, sessions=[_session("newest", "main"), _session("old", "main")]))
    assert _run(capsys, "show")[0] == 0
    assert server.sent("session.receipt")[0]["session_id"] == "newest"
    asked = [body["branch"] for body in server.sent("session.list")]
    assert asked == ([""] if detached else ["feat/oauth", ""])
    server.sessions = []
    assert _run(capsys, "show") == (
        1,
        "",
        "No session of yours is recorded for this repository.\n",
    )


def test_outside_a_checkout_it_names_the_way_out(monkeypatch, tmp_path, wired, capsys) -> None:
    server = wired(_Server(RECEIPT))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "plain").mkdir()
    monkeypatch.chdir(tmp_path / "plain")
    assert _run(capsys, "show") == (
        2,
        "",
        "loom session show: not in a checkout with a remote; name a session "
        "(loom session list --org acme)\n",
    )
    assert server.calls == []


def test_every_page_of_a_long_session_is_one_receipt(wired, capsys) -> None:
    pages = [
        _with(reads=RECEIPT["reads"][:3], next_cursor="p2"),
        _with(reads=RECEIPT["reads"][3:], degraded=["session: cost_unread"]),
    ]
    server = wired(_Server(*pages))
    code, out, err = _run(capsys, "show", SID, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == RECEIPT | {"degraded": ["session: cost_unread"]}
    first, second = server.sent("session.receipt")
    assert second == first | {"cursor": "p2"}
    server.pages = pages
    assert _run(capsys, "show", SID) == (0, SAMPLE, "degraded: session: cost_unread\n")


def test_a_lost_page_leaves_neither_reads_nor_totals(wired, capsys) -> None:
    lost = {"reads": None, "totals": None, "degraded": ["session: reads_unread"]}
    wired(_Server(_with(reads=RECEIPT["reads"][:3], next_cursor="p2"), _with(**lost)))
    code, out, err = _run(capsys, "show", SID, "--json")
    assert (code, json.loads(out), err) == (0, RECEIPT | lost, "")


def test_a_session_without_a_run_is_asked_for_further_back(wired, capsys) -> None:
    server = wired(_Server(NOTHING, RECEIPT))
    assert _run(capsys, "show", SID) == (0, SAMPLE, "")
    assert [body.get("since_hours") for body in server.sent("session.receipt")] == [None, 4320]


def test_no_such_session_exits_1(wired, capsys) -> None:
    SessionReceiptOutput.model_validate(NOTHING)
    wired(_Server(NOTHING))
    assert _run(capsys, "show", "nope") == (1, "", "No such session.\n")
    code, out, err = _run(capsys, "show", "nope", "--json")
    assert (code, json.loads(out), err) == (1, NOTHING, "No such session.\n")


@pytest.mark.parametrize("action", [("show", SID), ("list",)])
@pytest.mark.parametrize(
    "detail",
    # The second is FastAPI's own, from a server that does not answer a missed route itself.
    [{"code": "UNKNOWN_OP", "message": "no operation of that name"}, "Not Found"],
    ids=["coded", "uncoded"],
)
def test_an_older_server_is_named(wired, capsys, detail: object, action: tuple[str, ...]) -> None:
    wired(lambda _: httpx.Response(404, json={"detail": detail}))
    assert _run(capsys, *action) == (
        1,
        "",
        f"loom session {action[0]}: this server has no session receipts yet\n",
    )


def test_list_prints_whole_ids_and_says_when_more_match(wired, capsys) -> None:
    rows = [_session(SID, "feat/oauth"), _session("s-2", "", client="codex", memories_served=0)]
    SessionListOutput.model_validate({"sessions": rows})
    server = wired(_Server(sessions=rows))
    table = [
        "SESSION                               CLIENT       LAST ACTIVITY         "
        "REPO @ BRANCH          MEMORIES",
        f"{SID}  Claude Code  2026-12-22 10:16 UTC  acme/app @ feat/oauth         9",
        "s-2                                   Codex        2026-12-22 10:16 UTC  "
        "acme/app                      0",
    ]
    assert _run(capsys, "list") == (0, "\n".join(table) + "\n", "")
    assert "namespace" not in server.sent("session.list")[0]
    code, out, _ = _run(capsys, "list", "--namespace", "team", "--limit", "1")
    more = "More sessions match; raise --limit (at most 100) or name a --branch."
    assert code == 0 and out.splitlines()[-1] == more
    asked = server.sent("session.list")[1]
    assert (asked["namespace"], asked["limit"]) == ("team", 1)
    assert _run(capsys, "list", "--branch", "none") == (0, "No session matches.\n", "")


@pytest.mark.parametrize(
    "argv",
    [("show", SID, "--cost", "--memory"), ("list", "--limit", "0"), ("list", "--limit", "101"), ()],
)
def test_a_usage_error_exits_2_before_any_request(wired, capsys, argv: tuple[str, ...]) -> None:
    server = wired(_Server(RECEIPT))
    with pytest.raises(SystemExit) as stopped:
        _run(capsys, *argv)
    assert stopped.value.code == 2 and server.calls == []


def test_no_stored_session_and_no_org_exits_2(wired, capsys, monkeypatch) -> None:
    server = wired(_Server(RECEIPT))
    monkeypatch.delenv("LOOM_API_KEY")
    code = cli.main(["session", "list"])
    printed = capsys.readouterr()
    assert (code, printed.out, server.calls) == (2, "", [])
    assert printed.err == "loom session list: not signed in; run `loom login`, or pass --org\n"

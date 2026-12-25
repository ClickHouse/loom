"""`loom memory prune` (the Python SDK's command): what it lists, the command it ends with,
and that `--apply` changes exactly the memories it printed, at the versions printed."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_memory_prune

from server.memory.api.models_apply import MemoryApplyInput
from server.memory.api.models_clean_up import MemoryCleanUpInput, MemoryCleanUpOutput
from server.memory.domain.lineage import MEMORY_RESTORE_WINDOW
from tests.unit.cli_commands import parsed
from tests.unit.test_cli_curator import _wired

WHY_NOT = "This namespace removes memories by age. You can lower their confidence."
UNTIL = "6 January from Memories > Recently deleted."
# Above 2^53: a version sent as a number would be another one.
VERSION = "1790000000000000123"


def _row(
    key: str,
    reason: str,
    agent: str = "bot",
    user_id: str = "-",
    session_id: str = "-",
    **more: str,
) -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_id": "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
        "version_text": VERSION,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "reason": reason,
        **more,
    }


class _Server:
    """A server that answers each group with the rows set for it and applies every row but
    those named in `refuses`, until the call that writes as `down`; each body is one the
    op's input model accepts. `lacks_op`: a build that does not serve memory.clean_up."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.more = 0
        self.answer: dict[str, Any] = {}
        self.refuses: dict[str, str] = {}
        self.down = ""
        self.lacks_op = False
        self.applied: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        if op == "memory.clean_up" and self.lacks_op:
            detail = {"code": "UNKNOWN_OP", "message": f"no operation {op!r}"}
            return httpx.Response(404, json={"detail": detail})
        if op == "memory.clean_up":
            group = MemoryCleanUpInput.model_validate(body).group
            assert group is not None
            rows = self.rows.get(group, [])
            total = len(rows) + self.more
            answer = {"groups": [{"group": group, "total": total}], "rows": rows, **self.answer}
            MemoryCleanUpOutput.model_validate(answer)
            return httpx.Response(200, json=answer)
        assert op == "memory.apply"
        MemoryApplyInput.model_validate(body)
        if body["agent"] == self.down:
            return httpx.Response(403, json={"detail": {"code": "FORBIDDEN_SCOPE"}})
        self.applied.append(body)
        keys = [row["memory_key"] for row in body["target"]["rows"]]
        rows = [
            {
                "memory_key": key,
                "status": "refused" if key in self.refuses else "applied",
                "detail": self.refuses.get(key, ""),
            }
            for key in keys
        ]
        refused = sum(row["status"] == "refused" for row in rows)
        counts = {"applied": len(rows) - refused, "refused": refused}
        return httpx.Response(200, json={"rows": rows, **counts})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    class Today(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 12, 23)

    monkeypatch.setattr(cli_memory_prune, "date", Today)
    return _wired(monkeypatch, tmp_path, _Server())


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str], str]:
    code = cli.main(["memory", "prune", "--org", "acme", "--namespace", "team", *args])
    printed = capsys.readouterr()
    return code, printed.out.splitlines(), printed.err


def test_it_lists_every_group_and_ends_with_a_command_that_runs(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.rows = {
        "unused": [_row("deploy", "Served on 14 days to agents that report use; none used it")],
        "not_served": [_row("two\nlines", "Not served since 12 August")],
    }
    code, out, _ = _run(capsys)
    assert code == 0
    assert out[:-1] == [
        "Misleading (0)",
        "No use reported (1)",
        "  deploy  Served on 14 days to agents that report use; none used it",
        "Not served (1)",
        "  two\\nlines  Not served since 12 August",
    ]
    said, command = out[-1].split(": ")
    assert said == "Nothing was changed. To expire the memories of one group"
    assert command.startswith("loom memory prune --group unused --apply")
    assert server.applied == []

    # The command it ends with, copied, runs.
    args = parsed(command)
    assert (args.namespace, args.org, args.group, args.apply) == ("team", "acme", "unused", True)
    assert cli.main(command.split()[1:]) == 0
    assert [body["target"]["rows"] for body in server.applied] == [
        [{"memory_key": "deploy", "version": VERSION}]
    ]


def test_a_row_says_when_it_was_last_served_and_what_it_came_from(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.rows = {
        "misleading": [
            _row("a", "x", last_served_on="2026-12-20", source_ref="https://example.test/runbook"),
            _row("b", "x", last_served_on="2025-12-23"),
            _row("c", "x", source_ref="two\nlines"),
        ],
        # Its reason names the day already.
        "not_served": [_row("d", "Not served since 12 August", last_served_on="2026-08-12")],
    }
    _, out, _ = _run(capsys)
    assert out[:-1] == [
        "Misleading (3)",
        "  a  x · last served 20 December · from https://example.test/runbook",
        "  b  x · last served 23 December 2025",
        "  c  x · from two\\nlines",
        "No use reported (0)",
        "Not served (1)",
        "  d  Not served since 12 August",
    ]


def test_apply_expires_the_rows_printed_one_call_for_each_writer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    other = _row("b", "x", "ci", user_id="u-1", session_id="s-1")
    server.rows = {"misleading": [_row("a", "x"), other, _row("c", "x")]}
    server.more = 7
    server.refuses = {
        "c": "PRECONDITION_FAILED: the head carries another version",
        "b": "locked read_only: held",
    }
    code, out, _ = _run(capsys, "--group", "misleading", "--apply")
    assert code == 0
    assert out == [
        "Misleading (10, the first 3 shown)",
        "  a  x",
        "  b  x",
        "  c  x",
        f"Expired 1 memory. You can restore it until {UNTIL}",
        "1 had changed and was left.",
        "Not changed: b: locked read_only: held",
        "7 more in this group. Run it again to see and expire the next 7.",
    ]
    assert [
        (b["agent"], b["user_id"], b["session_id"], [r["memory_key"] for r in b["target"]["rows"]])
        for b in server.applied
    ] == [
        ("bot", "-", "-", ["a", "c"]),
        ("ci", "u-1", "s-1", ["b"]),
    ]
    sent = server.applied[0]
    assert (sent["action"], sent["expire"], sent["reason"], sent["dry_run"]) == (
        "expire",
        {"ttl_seconds": 1, "on_expire": "tombstone"},
        "Misleading",
        False,
    )
    assert cli_memory_prune.RESTORE_DAYS == MEMORY_RESTORE_WINDOW.days


def test_demote_lowers_the_confidence_and_says_nothing_of_the_rest(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.rows = {"unused": [_row("a", "x"), _row("b", "x")]}
    server.more = 7
    code, out, _ = _run(capsys, "--group", "unused", "--demote", "--apply")
    assert (code, out[-1]) == (0, "Lowered the confidence of 2 memories.")
    assert server.applied[0]["demote"] == {"confidence_factor": 0.5}


def test_a_namespace_that_removes_by_age_expires_nothing_and_names_demote(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.rows = {"misleading": [_row("a", "x")]}
    server.answer = {"may_expire": False, "why_not": WHY_NOT}
    code, out, _ = _run(capsys, "--group", "misleading", "--apply")
    assert code == 1
    assert out[-2] == WHY_NOT
    said, command = out[-1].split(": ")
    assert said == "Nothing was changed. To lower the confidence of the memories of one group"
    assert command.startswith("loom memory prune --group misleading --demote --apply")
    assert server.applied == []


def test_no_rows_and_groups_that_were_not_judged(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(capsys)[:2] == (
        0,
        ["Misleading (0)", "No use reported (0)", "Not served (0)", "Nothing to clean up."],
    )
    server.answer = {"receipts_since": "2026-11-03"}
    assert _run(capsys, "--group", "unused")[:2] == (
        0,
        [
            "No use reported: this needs 90 days of kept reads. Loom has kept reads since 3 November."
        ],
    )
    server.answer = {"degraded": ["memory.clean_up: unused_unread"]}
    code, out, err = _run(capsys, "--group", "unused")
    assert (code, out) == (1, ["No use reported: could not be read. Try again in a minute."])
    assert "memory.clean_up: unused_unread" in err


def test_apply_needs_a_group_and_a_run_that_changed_nothing_fails(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "--apply")
    assert (code, out) == (2, [])
    assert "--group" in err
    server.rows = {"misleading": [_row("a", "x")]}
    server.refuses = {"a": "NOT_FOUND: no live row"}
    code, out, _ = _run(capsys, "--group", "misleading", "--apply")
    assert (code, out[-2:]) == (1, ["Expired 0 memories.", "1 had changed and was left."])


def test_json_prints_the_answers_alone(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    server.rows = {"misleading": [_row("a", "x")]}
    _, out, _ = _run(capsys, "--json")
    assert set(json.loads("\n".join(out))["groups"]) == set(cli_memory_prune.GROUPS)
    _, out, _ = _run(capsys, "--group", "misleading", "--apply", "--json")
    answer = json.loads("\n".join(out))
    assert [row["memory_key"] for row in answer["groups"]["misleading"]["rows"]] == ["a"]
    assert [call["applied"] for call in answer["applied"]] == [1]


def test_json_keeps_what_was_applied_before_a_call_failed(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.rows = {"misleading": [_row("a", "x"), _row("b", "x", "ci")]}
    server.down = "ci"
    code, out, err = _run(capsys, "--group", "misleading", "--apply", "--json")
    applied = json.loads("\n".join(out))["applied"]
    assert [row["memory_key"] for call in applied for row in call["rows"]] == ["a"]
    assert code == 1 and "FORBIDDEN_SCOPE" in err


def test_a_server_without_the_op_is_named_as_the_cause(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.lacks_op = True
    assert _run(capsys) == (
        1,
        [],
        "loom memory prune: this server does not support memory.clean_up; nothing was read\n",
    )


def test_a_group_whose_listed_memories_all_changed_is_not_called_clean(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.more = 500
    assert _run(capsys, "--group", "misleading")[:2] == (
        0,
        ["Misleading (500)", cli_memory_prune.ALL_CHANGED],
    )


def test_a_namespace_that_starts_with_a_dash_is_printed_as_one_word(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.rows = {"misleading": [_row("a", "x")]}
    assert cli.main(["memory", "prune", "--org", "acme", "--namespace=-team"]) == 0
    command = capsys.readouterr().out.splitlines()[-1].split(": ")[1]
    assert parsed(command).namespace == "-team"

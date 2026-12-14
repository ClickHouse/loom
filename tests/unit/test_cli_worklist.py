"""`loom worklist` (the Python SDK's command): each kind's total, reason and settling
role, the kinds that were not listed with their cause, and one kind's rows.

These tests fail when the command lists rows nobody asked for, sends a limit of its own,
prints a number for a kind that was not read, prints a value or an id of a row, hides a
scan cap, and when an unknown kind or a refusal exits 0; and when an upstream change is not
printed under its upstream, or a printed command does not run where the row is.
"""

from __future__ import annotations

import json
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_fields, cli_proposals

from server.cli.login import SDK_COMMANDS
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistEntry,
    WorklistItem,
    WorklistKind,
    WorklistNotListed,
)
from server.memory.api.models_upstream import SuccessorRef, UpstreamChange
from server.memory.domain.worklist import KINDS, SERVED_COVERS
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
AT = "2027-01-12T12:00:00"
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
TOTALS = {"conflict": 12, "evidence_changed": 2, "stale_verification": 0, "proposal": 3}
# The fake deployment's own kinds are the memory-row kinds; a kind of entries is one a
# test hands it.
ROW_KINDS = tuple(k for k in KINDS if k.row)
MEMORY_ID = "00000000-0000-0000-0000-000000000001"


def _item(key: str, **more: Any) -> WorklistItem:
    fields = {
        "kind": "conflict",
        "memory_key": key,
        "memory_id": MEMORY_ID,
        "version": 424242,
        "agent": "sre-agent",
        "user_id": "-",
        "session_id": "-",
        "source_class": "agent",
        "sensitivity": "normal",
        "updated_at": AT,
        "served_count": 9,
        "served_agents": 2,
        "last_served_at": AT,
        "used_count": 0,
        "harm_count": 0,
        **more,
    }
    return WorklistItem(**fields)


class _Server:
    """A deployment's `namespace.worklist`: each body is kept and read through the
    operation's input model, and the answer is its output model's. A kind is listed only
    when the call names it."""

    def __init__(
        self,
        items: list[WorklistItem] | None = None,
        entries: list[WorklistEntry] | None = None,
        not_listed: list[WorklistNotListed] | None = None,
        capped: str = "",
        served_recorded: bool = True,
        refusal: tuple[int, dict[str, Any]] | None = None,
    ) -> None:
        self.items, self.entries = items or [], entries or []
        self.not_listed = not_listed or []
        self.capped, self.served_recorded, self.refusal = capped, served_recorded, refusal
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/namespace.worklist"
        body = json.loads(request.content)
        # The session's own identity rides every call; the rest is what the command sent.
        session = {name: body.pop(name) for name in SESSION}
        assert session == SESSION, session
        self.calls.append(body)
        if self.refusal:
            return httpx.Response(self.refusal[0], json={"detail": self.refusal[1]})
        asked = NamespaceWorklistInput.model_validate(body)
        named = set(asked.kinds or [])
        known = {k.kind for k in ROW_KINDS} | {e.kind for e in (*self.entries, *self.not_listed)}
        answer = NamespaceWorklistOutput(
            org=asked.org,
            namespace=asked.namespace,
            computed_at=AT,
            window_days=asked.window_days,
            kinds=[
                WorklistKind(
                    kind=k.kind,
                    total=TOTALS[k.kind],
                    truncated=TOTALS[k.kind] > asked.limit,
                    reason=k.reason,
                    settle_op=k.settle_op,
                    settle_role=k.settle_role,
                    capped=k.kind == self.capped,
                )
                for k in ROW_KINDS
            ]
            + [
                WorklistKind(
                    kind=kind,
                    total=len([e for e in self.entries if e.kind == kind]),
                    truncated=False,
                    reason=f"Why a {kind} waits.",
                    settle_op="knowledge.reports.decide",
                    settle_role="writer",
                    capped=kind == self.capped,
                    groups_total=len({e.upstream.key for e in self.entries if e.upstream})
                    if kind == "upstream_changed"
                    else None,
                )
                for kind in dict.fromkeys(e.kind for e in self.entries)
            ],
            items=[i for i in self.items if i.kind in named][: asked.limit],
            entries=[e for e in self.entries if e.kind in named][: asked.limit],
            not_listed=self.not_listed,
            unknown_kinds=sorted(named - known),
            served_recorded=self.served_recorded,
            served_covers=SERVED_COVERS,
        )
        return httpx.Response(200, json=answer.model_dump(mode="json"))


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(NOW).time)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["worklist", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_is_in_both_command_lists() -> None:
    assert "worklist" in cli.COMMANDS and "worklist" in SDK_COMMANDS


def test_without_a_kind_it_prints_each_kind_and_lists_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(items=[_item("deploy/window")]))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    # The call counts every kind and lists none, and sends no limit of its own.
    assert server.calls == [{"org": "acme", "namespace": "team", "kinds": []}]
    by_name = {k.kind: k for k in ROW_KINDS}
    assert out.split("\n") == [
        "conflict: 12 waiting, settled by admin (conflicts.resolve)",
        f"  {by_name['conflict'].reason}",
        "evidence_changed: 2 waiting, settled by writer (memory.update_by_id)",
        f"  {by_name['evidence_changed'].reason}",
        "stale_verification: 0 waiting, settled by writer (memory.verify)",
        f"  {by_name['stale_verification'].reason}",
        "proposal: 3 waiting, settled by writer (memory.proposal_decide)",
        f"  {by_name['proposal'].reason}",
        "",
    ]
    assert "deploy/window" not in out


def test_a_kind_that_was_not_read_is_named_with_its_cause_and_no_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    not_listed = [
        WorklistNotListed(kind="review", cause="role", listing_role="admin", code=""),
        WorklistNotListed(
            kind="report", cause="unavailable", listing_role="writer", code="BACKEND_UNAVAILABLE"
        ),
    ]
    _wired(monkeypatch, tmp_path, _Server(not_listed=not_listed))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    assert out.split("\n")[-4:] == [
        "not listed",
        "  review: not shown to your role (listed for admin)",
        "  report: could not be read (BACKEND_UNAVAILABLE)",
        "",
    ]
    # Naming a kind that was not read prints no row and no count for it.
    code, out, err = _run(capsys, "--kind", "review")
    assert (code, err) == (0, "")
    assert out.split("\n")[-2] == "  report: could not be read (BACKEND_UNAVAILABLE)"


def test_a_named_kind_lists_its_memory_rows_without_a_value_or_an_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    items = [
        _item("deploy/window"),
        _item("oncall/rota", user_id="ada", session_id="s1", served_count=0, served_agents=0),
        _item("proposal/one", kind="proposal"),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(items=items, capped="conflict"))
    code, out, err = _run(capsys, "--kind", "conflict", "--limit", "20")
    assert (code, err) == (0, "")
    assert server.calls == [
        {"org": "acme", "namespace": "team", "kinds": ["conflict"], "limit": 20}
    ]
    lines = out.split("\n")
    # A read that stopped at a scan cap says its total is a floor.
    assert lines[0] == "conflict: at least 12 waiting, settled by admin (conflicts.resolve)"
    assert lines[-4:] == [
        "conflict: 2 of 12 listed",
        "  deploy/window  by sre-agent  served 9 times to 2 agents  written 3d ago",
        "  oncall/rota  by sre-agent, user ada, session s1  served 0 times to 0 agents"
        "  written 3d ago",
        "",
    ]
    assert "proposal/one" not in out
    assert MEMORY_ID not in out and "424242" not in out


def test_a_changed_evidence_row_prints_the_state_of_its_cited_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row of changed evidence does not say whether its document changed or
    is gone, or when a row of another kind prints a state."""
    items = [
        _item("refunds/annual", kind="evidence_changed", state="source_changed"),
        _item("refunds/monthly", kind="evidence_changed", state="source_gone"),
    ]
    _wired(monkeypatch, tmp_path, _Server(items=items))
    code, out, err = _run(capsys, "--kind", "evidence_changed")
    assert (code, err) == (0, "")
    assert out.split("\n")[-4:] == [
        "evidence_changed: 2 of 2 listed",
        "  refunds/annual  source_changed  by sre-agent  served 9 times to 2 agents"
        "  written 3d ago",
        "  refunds/monthly  source_gone  by sre-agent  served 9 times to 2 agents  written 3d ago",
        "",
    ]


def test_a_namespace_with_no_served_read_prints_no_served_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _Server(items=[_item("deploy/window", served_count=0)], served_recorded=False)
    _wired(monkeypatch, tmp_path, server)
    code, out, _ = _run(capsys, "--kind", "conflict")
    assert code == 0
    assert out.split("\n")[-4:] == [
        "conflict: 1 of 12 listed",
        "  no served read is recorded in the last 30 days; the order is by last write",
        "  deploy/window  by sre-agent  written 3d ago",
        "",
    ]


def test_a_named_kind_that_is_not_a_memory_row_lists_its_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        WorklistEntry(
            kind="report",
            target_kind="document",
            target_key="handbook/oncall.md",
            agent="-",
            ref="rep-1",
            revision=4,
            state="open",
            label="On-call\nhandbook",
            waiting_since=AT,
        ),
        WorklistEntry(
            kind="report",
            target_kind="memory",
            target_key="deploy/window",
            agent="sre-agent",
            ref="",
            revision=None,
            state="triaged",
            label="Deploy window",
            waiting_since=AT,
        ),
    ]
    _wired(monkeypatch, tmp_path, _Server(entries=entries))
    code, out, err = _run(capsys, "--kind", "report")
    assert (code, err) == (0, "")
    assert out.split("\n")[-4:] == [
        "report: 2 of 2 listed",
        # A line break in a label a writer chose is shown escaped.
        "  On-call\\nhandbook  open  document handbook/oncall.md revision 4  waiting 3d",
        "  Deploy window  triaged  memory deploy/window  waiting 3d",
        "",
    ]


def test_json_prints_the_operations_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server(items=[_item("deploy/window")]))
    code, out, err = _run(capsys, "--kind", "conflict", "--json")
    assert (code, err) == (0, "")
    answer = NamespaceWorklistOutput.model_validate(json.loads(out))
    assert [i.memory_key for i in answer.items] == ["deploy/window"]
    assert [k.kind for k in answer.kinds] == [k.kind for k in ROW_KINDS]


def test_a_kind_the_server_does_not_know_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    code, out, err = _run(capsys, "--kind", "later_kind")
    assert code == 1
    assert err == "loom worklist: the server does not know the kind 'later_kind'\n"
    # The kinds the server does know are still printed.
    assert out.startswith("conflict: 12 waiting")


def test_a_refusal_exits_1_with_the_servers_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = (
        403,
        {"code": "AUTH_INSUFFICIENT", "message": "the token is narrowed to one user"},
    )
    _wired(monkeypatch, tmp_path, _Server(refusal=refusal))
    code, out, err = _run(capsys)
    assert (code, out) == (1, "")
    assert err.startswith("loom worklist: ") and "narrowed to one user" in err


def _upstream_entry(
    key: str, upstream_key: str, change: str = "revised", **more: Any
) -> WorklistEntry:
    """An `upstream_changed` entry: the row at `key` rests on `upstream_key`."""
    change_fields = {
        "relation": more.pop("relation", "depends_on"),
        "changed_by": more.pop(
            "changed_by", None if change in ("retired", "expired") else "human:ana"
        ),
        "successor": more.pop("successor", None),
        "also_settles_other_writers": more.pop("others", 0),
    }
    return WorklistEntry(
        kind="upstream_changed",
        target_kind="memory",
        target_key=key,
        agent=more.pop("agent", "sre-agent"),
        ref=MEMORY_ID,
        revision=None,
        state=change,
        label=key,
        waiting_since=AT,
        user_id=more.pop("user_id", "-"),
        session_id="-",
        upstream=UpstreamChange(
            key=upstream_key,
            memory_id="up-1",
            agent="docs",
            user_id="-",
            session_id="-",
            change=change,
            changed_at=AT,
            since=AT,
            **change_fields,
        ),
        upstream_changed_rows=1,
        upstream_dependents_flagged=more.pop("flagged"),
    )


UPSTREAM_ENTRIES = [
    _upstream_entry("decisions/db", "runbooks/deploy", flagged=2),
    _upstream_entry("decisions/cache", "runbooks/deploy", flagged=2, user_id="ada", others=1),
    _upstream_entry(
        "ops/deploy $env",
        "policy/old",
        "retired",
        relation="derived_from",
        flagged=2,
        successor=SuccessorRef(
            key="policy/new", memory_id="up-2", agent="docs", user_id="-", session_id="-"
        ),
    ),
    _upstream_entry("@inbox/triage", "policy/old", "retired", flagged=2),
]


def test_upstream_changes_print_under_their_upstream_with_a_command_that_removes_the_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(
        monkeypatch, tmp_path, _Server(entries=UPSTREAM_ENTRIES, capped="upstream_changed")
    )
    code = cli.main(
        ["worklist", "--kind", "upstream_changed", "--namespace", "team", "--org", "acme"]
        + ["--server", "http://example.invalid"]
    )
    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    assert server.calls == [{"org": "acme", "namespace": "team", "kinds": ["upstream_changed"]}]
    lines = out.split("\n")
    # The summary line names the changed upstreams, a floor when the walk was capped.
    assert (
        "upstream_changed: at least 4 waiting on at least 2 changed upstreams,"
        " settled by writer (knowledge.reports.decide)"
    ) in lines
    remove = (
        "loom call memory.link --namespace team --org acme --server http://example.invalid {}"
        " to_key=policy/old"
        " relation={} tombstone:=true"
    )
    assert lines[-10:] == [
        "upstream_changed: 2 of at least 2 changed upstreams",
        # The walk was capped, so each upstream's count is a floor too.
        "  runbooks/deploy revised 2027-01-12 by human:ana: at least 2 memories rest on it",
        "    decisions/db  depends_on  by sre-agent",
        "    decisions/cache  depends_on  by sre-agent user ada"
        "  (+1 rows of other writers at this key)",
        # A retired upstream names no writer, and names what replaced it.
        "  policy/old retired 2027-01-12: at least 2 memories rest on it; replaced by policy/new",
        "    ops/deploy $env  derived_from  by sre-agent",
        "      remove: " + remove.format("'from_key=ops/deploy $env'", "derived_from"),
        "    @inbox/triage  depends_on  by sre-agent",
        # A key that starts with `@` is sent as JSON, which `loom call` reads as no file.
        "      remove: " + remove.format("'from_key:=\"@inbox/triage\"'", "depends_on"),
        "",
    ]
    removes = [line.split("remove: ", 1)[1] for line in lines if "remove: " in line]
    assert removes == [
        remove.format("'from_key=ops/deploy $env'", "derived_from"),
        remove.format("'from_key:=\"@inbox/triage\"'", "depends_on"),
    ]
    # Each command, as a shell splits it, sends the row's key as it is to its namespace.
    bodies = []
    for command in removes:
        words = shlex.split(command)
        assert words[:7] == ["loom", "call", "memory.link", "--namespace", "team", "--org", "acme"]
        bodies.append(cli_fields.build_body("memory.link", words[9:]))
    assert bodies == [
        {
            "from_key": "ops/deploy $env",
            "to_key": "policy/old",
            "relation": "derived_from",
            "tombstone": True,
        },
        {
            "from_key": "@inbox/triage",
            "to_key": "policy/old",
            "relation": "depends_on",
            "tombstone": True,
        },
    ]


def test_an_upstream_key_lists_its_kind_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(entries=UPSTREAM_ENTRIES[:2]))
    code, out, err = _run(capsys, "--upstream", "runbooks/deploy", "--limit", "5")
    assert (code, err) == (0, "")
    assert server.calls == [
        {
            "org": "acme",
            "namespace": "team",
            "kinds": ["upstream_changed"],
            "upstream_key": "runbooks/deploy",
            "limit": 5,
        }
    ]
    assert out.split("\n")[-5:] == [
        "upstream_changed: 1 of 1 changed upstream",
        "  runbooks/deploy revised 2027-01-12 by human:ana: 2 memories rest on it",
        "    decisions/db  depends_on  by sre-agent",
        "    decisions/cache  depends_on  by sre-agent user ada"
        "  (+1 rows of other writers at this key)",
        "",
    ]

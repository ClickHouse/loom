"""`loom knowledge source update --audience-admission`: each BOT=GROUP@CONVERSATION spec
read into the update's enrolments, sent with no other change but `--dry-run` or
`--preview-sha256`, the dry run's counts and confirm command printed, and the flags that
qualify a binding refused without one."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import knowledge_source as cli
from tests.unit.knowledge_source_cli import answer_every_call, run_source

UPDATE = ["update", "--namespace", "docs", "--org", "acme", "--name", "handbook"]
CALL = {"op": "knowledge.source.update", "org": "acme", "namespace": "docs", "name": "handbook"}
HASH = "ab" * 32


def test_each_spec_is_a_binding_of_its_bot() -> None:
    specs = ["desk-bot=group:eng@C0ENG", "desk-bot=ops@C0OPS", "triage-bot=group:a@b@C1"]
    assert cli.audience_bindings(specs, host_enforced=False, accountable=None) == [
        {
            "bot": "desk-bot",
            "bindings": [
                {"group": "group:eng", "conversation": "C0ENG"},
                {"group": "group:ops", "conversation": "C0OPS"},
            ],
        },
        # The conversation follows the last @.
        {"bot": "triage-bot", "bindings": [{"group": "group:a@b", "conversation": "C1"}]},
    ]
    host = cli.audience_bindings(["desk-bot=eng"], host_enforced=True, accountable="ann")
    assert host == [
        {
            "bot": "desk-bot",
            "bindings": [{"group": "group:eng", "host_enforced": True, "accountable": "ann"}],
        }
    ]


@pytest.mark.parametrize("spec", ["desk-bot", "=group:eng@C1", "desk-bot=group:eng", "b=g@C 1"])
def test_a_spec_without_its_bot_group_or_conversation_is_refused(spec: str) -> None:
    refused = cli.audience_bindings([spec], host_enforced=False, accountable=None)
    assert isinstance(refused, str) and refused.startswith(f"--audience-admission {spec}")


def _preview() -> dict[str, Any]:
    binding = {
        "bot": "desk-bot",
        "group": "group:eng",
        "conversation": "C0ENG",
        "host_enforced": False,
        "accountable": "ann",
        "members": 1,
        "members_within_bounds": False,
        "items": 9,
        "items_admitted": 0,
        "warnings": ["group_too_small"],
    }
    bot = {"bot": "desk-bot", "isolates_contexts": False, "write_cost": "Each write.", "remedy": ""}
    admitted = {"enrolments": [], "min_members": 2, "max_members": 50}
    admitted |= {"bindings": [binding], "bots": [bot], "preview_sha256": HASH}
    return {"name": "handbook", "audience_admission": admitted}


def test_the_dry_run_prints_what_each_binding_admits_and_the_confirm(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = answer_every_call(monkeypatch, 200, _preview())
    spec = ["--audience-admission", "desk-bot=group:eng@C0ENG", "--accountable", "ann"]
    assert run_source([*UPDATE, *spec, "--dry-run"]) == 0
    binding = {"group": "group:eng", "conversation": "C0ENG", "accountable": "ann"}
    enrolments = [{"bot": "desk-bot", "bindings": [binding]}]
    assert sent == [{**CALL, "audience_admission": enrolments, "dry_run": True}]
    err = capsys.readouterr().err.splitlines()
    assert err[:2] == [
        "desk-bot · group:eng in C0ENG: 1 member (a binding allows 2 to 50: admits "
        "nothing); 0 of 9 items admitted",
        "  warnings: group_too_small",
    ]
    assert f"Confirm with --preview-sha256 {HASH} in place of --dry-run." in err[-1]
    assert run_source([*UPDATE, *spec, "--preview-sha256", HASH]) == 0
    assert sent[-1] == {**CALL, "audience_admission": enrolments, "preview_sha256": HASH}


def test_the_dry_run_prints_the_presenters_and_the_accountable_persons_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the dry run leaves out counts the source card shows: on an observed
    source how many members present and whether the accountable person does, and else
    how many of the items' lists name the accountable person (`presenceLines`)."""
    answer = _preview()
    (binding,) = answer["audience_admission"]["bindings"]
    binding |= {"members": 4, "members_within_bounds": True, "items_accountable": 5}
    binding |= {"members_presenting": 3, "accountable_presenting": False}
    answer_every_call(monkeypatch, 200, answer)
    spec = ["--audience-admission", "desk-bot=group:eng@C0ENG", "--dry-run"]
    assert run_source([*UPDATE, *spec]) == 0
    assert capsys.readouterr().err.splitlines()[1:3] == [
        "  3 of 4 members present; items are admitted only when all of group:eng present",
        "  ann presents: no",
    ]
    binding |= {"members_presenting": None, "accountable_presenting": None}
    assert run_source([*UPDATE, *spec]) == 0
    assert capsys.readouterr().err.splitlines()[1] == "  ann is on 5 of 9 items' lists"


def test_a_group_that_does_not_resolve_has_no_bounds_and_an_unreadable_conversation_warns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a group with no members read is said to lie outside the bounds, which
    has no count to compare, or the card's words differ (`bindingLine`)."""
    answer = _preview()
    (binding,) = answer["audience_admission"]["bindings"]
    binding |= {"members": None, "conversation_state": "members_unread"}
    binding |= {"warnings": ["group_unresolved", "conversation_unreadable"]}
    answer_every_call(monkeypatch, 200, answer)
    spec = ["--audience-admission", "desk-bot=group:eng@C0ENG", "--dry-run"]
    assert run_source([*UPDATE, *spec]) == 0
    assert capsys.readouterr().err.splitlines()[:2] == [
        "desk-bot · group:eng in C0ENG: members unknown; 0 of 9 items admitted",
        "  warnings: group_unresolved, conversation_unreadable",
    ]


def test_clearing_sends_no_enrolment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = answer_every_call(monkeypatch, 200, {"name": "handbook"})
    assert run_source([*UPDATE, "--no-audience-admission"]) == 0
    assert sent == [{**CALL, "audience_admission": []}]
    # A dry run of no binding says it wrote nothing.
    answer = _preview()
    answer["audience_admission"] |= {"bindings": [], "bots": []}
    answer_every_call(monkeypatch, 200, answer)
    assert run_source([*UPDATE, "--no-audience-admission", "--dry-run"]) == 0
    assert capsys.readouterr().err.splitlines()[-1].startswith("No binding: nothing was written")


@pytest.mark.parametrize(
    "argv",
    [
        ["--accountable", "ann"],
        ["--host-enforced"],
        ["--preview-sha256", HASH],
        ["--audience-admission", "b=g@C1", "--pause"],
        ["--audience-admission", "b=g@C1", "--no-audience-admission"],
        # Clearing names no binding for them to qualify.
        ["--no-audience-admission", "--accountable", "ann"],
        ["--no-audience-admission", "--host-enforced"],
        ["--audience-admission", "b=g@C1", "--dry-run", "--preview-sha256", HASH],
        ["--audience-admission", "b=g"],
        ["--derivation", "resume", "--audience-admission", "b=g@C1"],
        ["--derivation", "resume", "--accountable", "ann"],
    ],
)
def test_a_refused_combination_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    sent = answer_every_call(monkeypatch, 200, {"name": "handbook"})
    assert run_source([*UPDATE, *argv]) == 2
    assert sent == []

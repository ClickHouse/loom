"""`loom review` for what a decision waits for, against a server answering as the wire
models serve them. These tests fail when `list` prints a row's kinds other than in words
or in another field than the seventh, leaves out the people of a row whose people wait or
the changes of a proposed revision, prints the words of a sensitive decision's revision,
leaves out what settles a stale one, or sends or replays another kind than `--kind`; when
`show` leaves out what the decision waits for, its people with how each is known, or its
proposed revision; when `correct` sends other people fields than its flags give, takes a
due date that is not one, or both sets and clears a field; when a sent correction does
not print the people it stored; and when `accept` or `decline` sends no revision id, or
`accept` no hash; and when a returned decision does not say whose kept version was
re-derived, or tells another writer it was theirs."""

from __future__ import annotations

import json
import shlex
from datetime import UTC, date, datetime
from typing import Any

import pytest
from loom import cli
from loom.cli_review import ACCEPTED, DECLINED, STALE_REVISION
from loom.decision import DecisionClient

from server.memory.api.models_decision import QueueItem, ReturnedOut
from server.memory.api.models_trust import (
    Confirmation,
    DecisionPeopleOut,
    ProposedRevisionOut,
    QuoteOut,
    RevisionChange,
    RevisionSource,
)
from tests.unit.test_sdk_review_command import (
    MID,
    SHA,
    _act,
    _decision,
    _list_cmd,
    _page,
    _queue_row,
    _reviewed,
    _run,
    _Server,
    _Stdin,
    server,
)

__all__ = ["server"]

SAID = datetime(2026, 11, 4, 9, 30, tzinfo=UTC)


def _revision(**over: Any) -> ProposedRevisionOut:
    out = ProposedRevisionOut(
        proposed_revision_id="p1",
        base_record_id="rec-1",
        said_at=SAID,
        source=RevisionSource(
            title="Release thread", origin="email", link="https://mail.example.com/t/1"
        ),
        quotes=[QuoteOut(text="we ship on monday now", speaker="Ana")],
        changes=[
            RevisionChange(field="outcome", current="Ship on Friday", proposed="Ship on Monday"),
            RevisionChange(field="owner", current="", proposed="Ana Diaz"),
        ],
    )
    for name, value in over.items():
        setattr(out, name, value)
    return out


def _recorded(**over: Any) -> Any:
    """A recorded decision's row: no item, no quote, no check flags."""
    item = QueueItem(title="", source_uri="")
    base = {"origin": "recorded", "item": item, "quote": None, "check_flags": []}
    return _queue_row(**{**base, "outcome": "Ship on Friday", **over})


def test_list_names_what_each_decision_waits_for_with_its_people_and_revision(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    revised = _recorded(
        confirmation=Confirmation(state="confirmed"),
        kind="proposed_revision",
        kinds=["proposed_revision", "people_lead"],
        proposed_revision=_revision(),
        owner="Ben",
        owner_basis="field",
        due=date(2026, 12, 1),
        due_basis="stated",
    )
    left = _recorded(kind="owner_inactive", kinds=["owner_inactive"], owner="Cy")
    left.memory_id = "m2"
    server.queue.append(_page(revised, left))
    assert _list_cmd() == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{MID}  confirmed  recorded  -  -  check flags: none  proposed revision, people lead",
        "    Ship on Friday",
        "    Owner: Ben (From a tracker field · not confirmed); Due: 2026-12-01 (From a quote)",
        "    Proposed revision p1 from Release thread, said 2026-11-04:",
        "      outcome: Ship on Friday -> Ship on Monday",
        "      owner: (none) -> Ana Diaz",
        "m2  unconfirmed  recorded  -  -  check flags: none  owner left",
        "    Ship on Friday",
        "    Owner: Cy",
    ]


def test_a_returned_decision_says_whose_kept_version_was_rederived(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = _recorded(
        kind="returned",
        kinds=["returned"],
        returned=ReturnedOut(confirmed_by="human:ana@acme.com", by_you=True),
    )
    theirs = _recorded(
        kind="returned",
        kinds=["returned"],
        returned=ReturnedOut(confirmed_by="human:ana@acme.com", by_you=False),
    )
    theirs.memory_id = "m2"
    unnamed = _recorded(kind="returned", kinds=["returned"], returned=ReturnedOut())
    unnamed.memory_id = "m3"
    server.queue.append(_page(mine, theirs, unnamed))
    assert _list_cmd() == 0
    rederived = "was re-derived from the collection's other sources."
    moved = "moved to a decision only its document's readers see."
    assert capsys.readouterr().out.splitlines() == [
        f"{MID}  unconfirmed  recorded  -  -  check flags: none  returned",
        "    Ship on Friday",
        f"    A version you confirmed {rederived} Your confirmed text {moved}",
        "m2  unconfirmed  recorded  -  -  check flags: none  returned",
        "    Ship on Friday",
        f"    A version ana@acme.com confirmed {rederived} The confirmed text {moved}",
        "m3  unconfirmed  recorded  -  -  check flags: none  returned",
        "    Ship on Friday",
        f"    A kept version {rederived} The kept text {moved}",
    ]


def test_a_sensitive_revision_lists_the_changed_fields_alone(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    hidden = _revision(
        stale=True,
        source=RevisionSource(origin="chat"),
        changes=[RevisionChange(field="outcome"), RevisionChange(field="due")],
        quotes=[QuoteOut(text="")],
    )
    row = _recorded(
        sensitivity="high",
        outcome="",
        kind="proposed_revision",
        kinds=["proposed_revision"],
        proposed_revision=hidden,
    )
    server.queue.append(_page(row))
    assert _list_cmd() == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[2:] == [
        "    Proposed revision p1 from a chat conversation, said 2026-11-04: changes outcome, due",
        f"    {STALE_REVISION}",
    ]


def test_list_sends_the_kind_and_its_next_page_replays_it(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.queue.append(_page(_queue_row(), next_cursor="c2"))
    assert _list_cmd("--kind", "people_lead", "--origin", "issue") == 0
    first = server.queued[-1]
    assert (first["kind"], first["origin"]) == ("people_lead", "issue")
    line = capsys.readouterr().out.splitlines()[-1]
    assert "--origin issue --kind people_lead" in line
    server.queue.append(_page())
    assert cli.main(shlex.split(line.removeprefix("Next page: "))[1:]) == 0
    assert server.queued[-1] == {**first, "cursor": "c2"}
    with pytest.raises(SystemExit):
        _list_cmd("--kind", "stale")


def test_show_prints_what_it_waits_for_its_people_and_its_revision(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answer = _decision(
        review_kinds=["proposed_revision", "people_lead"],
        owner="Ben",
        owner_basis="asserted",
        decision_maker="Ana",
        decision_maker_basis="reviewed",
        proposed_revision=_revision(),
    )
    assert _run() == 0
    out = capsys.readouterr().out.splitlines()
    assert "Waits for: proposed revision, people lead" in out
    # The people print after the quote, the decision maker first.
    quoted = out.index(
        "  so let's drop the Redis session cache and keep the in-process one at 18 MB"
    )
    assert out[quoted + 1 : quoted + 3] == [
        "Decision maker: Ana (Confirmed by a person)",
        "Owner: Ben (Not confirmed)",
    ]
    start = out.index("Proposed revision p1 from Release thread, said 2026-11-04:")
    assert out[start + 1 : start + 7] == [
        "  outcome: Ship on Friday -> Ship on Monday",
        "  owner: (none) -> Ana Diaz",
        "Source: https://mail.example.com/t/1",
        "Revision quote, Ana:",
        "  we ship on monday now",
        f"content_sha256 {SHA}",
    ]
    assert server.queued == []  # all of it from memory.get_by_id's answer


def test_correct_sends_the_people_fields_its_flags_give(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    people = ("--owner", "Ana Diaz", "--due", "2026-12-01", "--clear", "decision-maker")
    stored = DecisionPeopleOut(owner="Ana Diaz", due=date(2026, 12, 1), unlinked=["owner"])
    server.reviewed = _reviewed(content_sha256="d" * 64, stored_people=stored)
    assert _act("correct", "--sha256", SHA, *people, "--apply") == 0
    sent = server.reviews[-1]
    assert sent["fields"] == {"owner": "Ana Diaz", "due": "2026-12-01", "decision_maker": ""}
    assert capsys.readouterr().out.splitlines() == [
        f"Edited and confirmed by ana@acme.com (participant). content_sha256 {'d' * 64}",
        "Decision maker: (none)",
        "Owner: Ana Diaz (not linked to a person)",
        "Due: 2026-12-01",
    ]
    linked = DecisionPeopleOut(
        owner="ana@acme.com", owner_address="entity:person/ana", decision_maker="ben@acme.com"
    )
    server.reviewed = _reviewed(content_sha256="d" * 64, stored_people=linked)
    flags = ("--owner", "ana@acme.com", "--decision-maker", "ben@acme.com")
    assert _act("correct", "--sha256", SHA, *flags, "--apply") == 0
    assert capsys.readouterr().out.splitlines()[1:] == [
        "Decision maker: ben@acme.com (linked to a person)",
        "Owner: ana@acme.com (linked to entity:person/ana)",
    ]
    server.reviewed = _reviewed(stored_people=DecisionPeopleOut())
    assert _act("correct", "--sha256", SHA, "--clear", "due", "--clear", "owner", "--apply") == 0
    assert server.reviews[-1]["fields"] == {"due": "", "owner": ""}
    assert capsys.readouterr().out.splitlines()[1:] == ["Owner: (none)", "Due: (none)"]
    for bad in ("12/01/2026", "20261201", ""):
        with pytest.raises(SystemExit):
            _act("correct", "--sha256", SHA, "--due", bad)
    for flag in ("--owner", "--decision-maker"):
        with pytest.raises(SystemExit):
            _act("correct", "--sha256", SHA, flag, " ")
    with pytest.raises(SystemExit):
        _act("correct", "--sha256", SHA, "--clear", "outcome")


def test_correct_refuses_a_field_both_set_and_cleared(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    both = ("--owner", "Ana Diaz", "--clear", "owner", "--clear", "due")
    assert _act("correct", "--sha256", SHA, *both, "--apply") == 2
    assert server.reviews == []
    assert "both sets and clears --owner" in capsys.readouterr().err


def test_at_a_terminal_a_people_correction_shows_the_stored_people(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("y\n"))
    server.answer = _decision(owner="Ben", owner_basis="field")
    assert _act("correct", "--owner", "Ana Diaz", "--due", "2026-12-01") == 0
    out = capsys.readouterr().out
    assert "owner: Ben -> Ana Diaz\ndue: (none) -> 2026-12-01\n" in out
    assert server.reviews[-1]["if_match_sha256"] == SHA


def test_accept_and_decline_name_the_revision(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    assert _act("accept", "--revision", "p1", "--apply") == 2  # no hash off a terminal
    assert server.requests == []
    server.reviewed = _reviewed(content_sha256="e" * 64)
    assert _act("accept", "--revision", "p1", "--sha256", SHA, "--apply") == 0
    sent = server.reviews[-1]
    assert (sent["action"], sent["proposed_revision_id"], sent["if_match_sha256"]) == (
        "accept",
        "p1",
        SHA,
    )
    assert capsys.readouterr().out == (
        f"{ACCEPTED} Confirmed by ana@acme.com (participant). content_sha256 {'e' * 64}\n"
    )
    assert _act("decline", "--revision", "p1", "--note", "already shipped", "--apply") == 0
    sent = server.reviews[-1]
    assert sent["proposed_revision_id"] == "p1" and "if_match_sha256" not in sent
    assert sent["note"] == "already shipped"
    assert capsys.readouterr().out == f"{DECLINED}\n"
    with pytest.raises(SystemExit):
        _act("decline", "--apply")  # the revision is required
    with pytest.raises(SystemExit):
        _act("decline", "--revision", "p1", "--sha256", SHA)


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("proposed_revision_stale", "The decision changed after this was proposed."),
        ("rollout_incomplete", "Accepting waits until every server runs this release."),
    ],
)
def test_a_refused_accept_prints_the_servers_sentence(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    message: str,
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    server.refusal = {"code": "PRECONDITION_FAILED", "message": message, "reason": reason}
    assert _act("accept", "--revision", "p1", "--sha256", SHA, "--apply") == 1
    assert f"{message} ({reason})" in capsys.readouterr().err


def test_at_a_terminal_accept_shows_the_revision_and_sends_the_shown_hash(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("y\n"))
    server.answer = _decision(proposed_revision=_revision())
    assert _act("accept", "--revision", "p1") == 0
    captured = capsys.readouterr()
    assert "Proposed revision p1 from Release thread, said 2026-11-04:\n" in captured.out
    assert "Send accept for this text? [y/N] " in captured.err
    assert server.reviews[-1]["if_match_sha256"] == SHA


async def test_the_sdk_sends_the_revision_and_the_people_fields(server: _Server) -> None:
    from loom import Agent

    async with Agent(org="acme", namespace="eng", agent="a") as agent:
        await agent.decision.review(
            MID, "correct", if_match_sha256=SHA, if_version=str(2**60 + 1), due=date(2026, 12, 1)
        )
        await agent.decision.review(MID, "decline", proposed_revision_id="p1")
        server.queue.append(_page())
        await agent.decision.review_queue(kind="owner_inactive", origin="document")
    correct, decline = server.reviews
    assert correct["fields"] == {"due": "2026-12-01"}
    assert correct["if_version"] == str(2**60 + 1) and "if_version" not in decline
    assert (decline["action"], decline["proposed_revision_id"]) == ("decline", "p1")
    assert "fields" not in decline
    (queued,) = server.queued
    assert (queued["kind"], queued["origin"]) == ("owner_inactive", "document")
    with pytest.raises(ValueError):
        await DecisionClient(agent=None).review(MID, "verify")  # type: ignore[arg-type]
    assert json.loads(json.dumps(correct))["action"] == "correct"

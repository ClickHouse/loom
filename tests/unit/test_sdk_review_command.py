"""`loom review show`, against a server answering memory.get_by_id as the wire model
serves it. These tests fail when the command prints other lines than the decision, its
origin and confirmation, the quote as served (its offset text, never one made from
milliseconds), its check flags and its full hash; when `--history` prints a record
other than as stored (the actor's prefix, a correction's texts, a withdrawn reject);
when it prints review records the server did not read as a decision nobody reviewed; or
when it asks for the review records without `--history`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_review

from server.memory.api.models_crud import MemoryGetByIdOutput
from server.memory.api.models_trust import (
    CheckFlagOut,
    Confirmation,
    ConfirmedBy,
    QuoteOut,
    ReviewEntry,
)

MID = "6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11"
SHA = "c97ace4c8fef2cee8fa0f3c9f52aab18dbd4f42438afe362ffb8f75ce4c04b84"
SAID = datetime(2026, 11, 3, 14, 12, tzinfo=UTC)
QUOTE = QuoteOut(
    text="so let's drop the Redis session cache and keep the in-process one at 18 MB",
    turn_id=4,
    speaker="Ben",
    offset_start_ms=754_000,
    offset_end_ms=760_000,
    said_at=SAID,
    recording_file=1,
    recording_files=1,
    offset_text="12:34 into the recording",
)
FLAG = CheckFlagOut(
    category="number",
    text="18",
    field="quote",
    quote_index=0,
    char_start=67,
    char_end=69,
    offset_ms=754_000,
    said_at=SAID,
)


def _decision(**over: Any) -> dict[str, Any]:
    out = MemoryGetByIdOutput(
        found=True,
        memory_id=MID,
        namespace="eng",
        memory_key="decision:redis",
        memory_type="decision",
        value="Decided Drop the Redis session cache.",
        content_sha256=SHA,
        origin="meeting",
        confirmation=Confirmation(),
        check_flags=[FLAG],
        quote=QUOTE,
    )
    for name, value in over.items():
        setattr(out, name, value)
    return json.loads(out.model_dump_json())


def _review(at: str, action: str, actor: str, **over: Any) -> ReviewEntry:
    return ReviewEntry(
        review_id=over.pop("review_id", f"r-{at}"),
        action=action,
        via="decision.review",
        actor=actor,
        at=datetime.fromisoformat(f"2026-03-{at}:00+00:00"),
        participant=over.pop("participant", False),
        **over,
    )


class _Server:
    def __init__(self) -> None:
        self.answer: dict[str, Any] = _decision()
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            ops = [{"name": "memory.get_by_id", "required_role": "VIEWER"}]
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        assert op == "memory.get_by_id", op
        self.calls.append(json.loads(request.content))
        return httpx.Response(200, json=self.answer)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    wire = _Server()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def _run(*argv: str) -> int:
    return cli.main(["review", "show", MID, "--namespace", "eng", "--org", "acme", *argv])


def test_show_prints_the_decision_its_quote_flags_and_hash(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    saved = tmp_path / "d.json"
    assert _run("--save", str(saved)) == 0
    assert capsys.readouterr().out == (
        "Decided Drop the Redis session cache.\n"
        "From a meeting transcript · unconfirmed\n"
        "Quote, Ben · 12:34 into the recording · 2026-11-03 14:12 UTC:\n"
        "  so let's drop the Redis session cache and keep the in-process one at 18 MB\n"
        "Check the number 18 at 12:34 into the recording\n"
        f"content_sha256 {SHA}\n"
        f"Saved {saved}.\n"
    )
    assert json.loads(saved.read_text()) == {
        "memory_id": MID,
        "namespace": "eng",
        "content_sha256": SHA,
    }
    # The review records are asked for with --history only.
    assert [c.get("include_reviews") for c in server.calls] == [None]


def test_the_quote_offset_is_the_served_text(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    later = QUOTE.model_copy(
        update={
            "offset_start_ms": 5_000,
            "recording_file": 2,
            "recording_files": 2,
            "offset_text": "0:05 into recording 2 of 2",
            "said_at": datetime(2026, 11, 3, 14, 20, tzinfo=UTC),
            "link": "https://zoom.example/rec/2",
            "link_kind": "recording",
        }
    )
    server.answer = _decision(quote=later, check_flags=[])
    assert _run() == 0
    out = capsys.readouterr().out
    assert "Quote, Ben · 0:05 into recording 2 of 2 · 2026-11-03 14:20 UTC:\n" in out
    assert "Open: https://zoom.example/rec/2 (opens at the start)\n" in out
    # A quote with offset milliseconds and no offset text prints no offset.
    bare = later.model_copy(
        update={"offset_text": "", "link": "https://zoom.example/t", "link_kind": "transcript"}
    )
    server.answer = _decision(quote=bare, check_flags=[])
    assert _run() == 0
    out = capsys.readouterr().out
    assert "Quote, Ben · 2026-11-03 14:20 UTC:\n" in out
    assert "0:05" not in out
    assert "Open: https://zoom.example/t\n" in out


def test_the_confirmation_names_people_without_their_prefix(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    confirmed = Confirmation(
        state="confirmed",
        by=[
            ConfirmedBy(actor="human:ana@acme.com", at=SAID, participant=True),
            ConfirmedBy(actor="human:<erased>", at=SAID, participant=False),
        ],
        process_checked=True,
    )
    server.answer = _decision(confirmation=confirmed, check_flags=[])
    assert _run() == 0
    assert (
        "From a meeting transcript · confirmed by ana@acme.com (participant) and <erased>"
        " · checked by a process\n"
    ) in capsys.readouterr().out


def test_history_prints_each_record_as_stored(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    reviews = [
        _review("04T14:02", "confirm", "human:ana@acme.com", participant=True),
        _review(
            "05T09:40",
            "correct",
            "human:ben@acme.com",
            fields=["outcome", "alternatives"],
            before="Keep the in-process cache at 64 MB",
            after=None,
        ),
        _review("05T10:12", "withdraw", "human:ben@acme.com", withdraws="r-05T09:40"),
        _review(
            "06T08:00",
            "reject",
            "human:cy@acme.com",
            review_id="rej",
            reason="Not decided in this meeting",
        ),
        _review("06T08:05", "withdraw", "human:dee@acme.com", withdraws="rej", fields=["as_admin"]),
        _review("07T11:30", "process_checked", "process:ci-bot"),
        _review("08T12:00", "confirm", "<erased>", note="Checked with the team."),
    ]
    server.answer = _decision(check_flags=[], reviews=reviews)
    assert _run("--history") == 0
    out = capsys.readouterr().out.split(f"content_sha256 {SHA}\n")[1]
    assert out == (
        "2026-03-04 14:02 UTC  confirmed       ana@acme.com (participant)\n"
        "2026-03-05 09:40 UTC  corrected       ben@acme.com  changed: outcome, alternatives\n"
        "    before: Keep the in-process cache at 64 MB\n"
        "    after:  (text no longer kept)\n"
        "2026-03-05 10:12 UTC  withdrew        ben@acme.com\n"
        "2026-03-06 08:00 UTC  marked wrong    cy@acme.com  reason: Not decided in this meeting\n"
        "2026-03-06 08:05 UTC  reopened        dee@acme.com (namespace admin)\n"
        "2026-03-07 11:30 UTC  checked         ci-bot (process)\n"
        "2026-03-08 12:00 UTC  confirmed       <erased>\n"
        "    note: Checked with the team.\n"
    )
    assert [c.get("include_reviews") for c in server.calls] == [True]


@pytest.mark.parametrize(
    ("extra", "dropped"),
    [
        ({"degraded": ["decision_trust: review_records_unread (TimeoutError)"]}, ()),
        ({"degraded": ["decision_trust: review_records_over_cap"]}, ()),
        # A server a release behind: no confirmation, and include_reviews ignored.
        ({"ignored_args": ["include_reviews"]}, ("confirmation",)),
    ],
)
def test_reviews_the_server_did_not_read_never_print_as_none(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    dropped: tuple[str, ...],
) -> None:
    answer = {**_decision(check_flags=[]), **extra}
    for name in dropped:
        del answer[name]
    server.answer = answer
    assert _run("--history") == 0
    out = capsys.readouterr().out
    assert "From a meeting transcript · reviews could not be read\n" in out
    assert "unconfirmed" not in out
    assert out.endswith(f"content_sha256 {SHA}\nThe review history could not be read.\n")
    # A read with no records at all still says no one reviewed it: an empty history.
    server.answer = _decision(check_flags=[], reviews=[])
    assert _run("--history") == 0
    out = capsys.readouterr().out
    assert "· unconfirmed\n" in out and out.endswith(f"content_sha256 {SHA}\n")


def test_a_missing_or_other_row_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answer = {"found": False}
    assert _run() == 1
    assert "no decision" in capsys.readouterr().err
    server.answer = _decision(memory_type="semantic")
    assert _run() == 1


def test_the_command_keeps_no_actor_formatter_of_its_own() -> None:
    assert not hasattr(cli_review, "_actor_text")
    assert cli_review.actor_text.__module__ == "loom.cli_text"

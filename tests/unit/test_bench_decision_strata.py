"""bench/decision_strata.py: the free check, the dry and the paid run against a fake server,
quote placement, the gate with its committed files, and the generated page."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import json
import shutil
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import _http
from bench import decision_strata as b
from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain.decision_strata import Span
from server.knowledge.domain.transcripts import layout_transcript, parse_vtt
from tests.unit.clock_fake import ManualClock

FIXTURE = b.DATASET
SERVED = json.loads((FIXTURE / "served.json").read_text())
ALL = ",".join(STRATUM_ORIGINS)


@pytest.fixture(autouse=True)
def _no_run_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's defaults read these, so a machine that sets them would change a case."""
    for name in ("LOOM_ORG", "LOOM_PUSH_SUBJECT", "LOOM_PUSH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def data() -> b.Dataset:
    return b.load_dataset(FIXTURE)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(b, "_clock", clock.monotonic)
    monkeypatch.setattr(b, "_sleep", clock.async_sleep)
    return clock


def _copy(tmp_path: Path) -> Path:
    dataset = tmp_path / "dataset"
    shutil.copytree(FIXTURE, dataset)
    return dataset


def _rewrite(dataset: Path, name: str, edit: Any) -> None:
    rows = [json.loads(line) for line in (dataset / name).read_text().splitlines()]
    rows = edit(rows)
    (dataset / name).write_text("".join(json.dumps(r) + "\n" for r in rows))


def _rewrite_gold(dataset: Path, edit: Any) -> None:
    _rewrite(dataset, "gold.jsonl", edit)


# --- check ------------------------------------------------------------------------------------


def test_check_passes_on_the_example_set_and_prints_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert b.main(["check"]) == 0
    assert capsys.readouterr().out == ""


def test_check_prints_each_problem_of_a_broken_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dataset = _copy(tmp_path)

    def edit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows[1]["ref"] = rows[0]["ref"]  # a duplicate on meeting-1
        rows[2]["provenance"] = "person_verified"  # with no by key
        rows.append(
            {
                "ref": "lost",
                "item": "meeting-9",
                "support": [{"turn": 1}],
                "provenance": "unverified",
            }
        )
        return rows

    _rewrite_gold(dataset, edit)
    assert b.main(["check", "--dataset", str(dataset)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "gold m1-beta: duplicate ref",
        "gold lost: item meeting-9 is not in the set",
        "gold m2-sync: provenance person_verified needs a by key",
    ]


def test_check_names_the_file_line_and_field_of_a_malformed_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dataset = _copy(tmp_path)
    _rewrite_gold(dataset, lambda rows: [{**rows[0], "provenance": "drafted"}, *rows[1:]])
    assert b.main(["check", "--dataset", str(dataset)]) == 1
    assert capsys.readouterr().err.strip() == (
        "gold.jsonl:1: provenance: needs one of unverified, person_written, person_verified"
    )


def _first_speaker(name: str) -> Any:
    return lambda r: {**r, "turns": [{**r["turns"][0], "speaker": name}, *r["turns"][1:]]}


VOICE = (
    "turns[0].speaker: a meeting speaker needs at most 80 characters, single spaces and no < or >"
)


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda r: {**r, "tittle": r["title"]}, "tittle: unknown field"),
        (
            lambda r: {**r, "turns": [{**r["turns"][0], "voice": "x"}, *r["turns"][1:]]},
            "turns[0].voice: unknown field",
        ),
        (lambda r: {**r, "licence": "CC BY 4.0"}, "licence: needs synthetic or an SPDX licence id"),
        (
            lambda r: {**r, "licence": "CC-BY-4.0"},
            "attribution: licence CC-BY-4.0 needs an attribution",
        ),
        # A served address maps back by its last segment, so an id holds none of / : #.
        (lambda r: {**r, "id": "meeting:1"}, "id: needs 1 to 40 of a-z, 0-9, _ and -"),
        (
            lambda r: {**r, "turns": [r["turns"][1], r["turns"][0], *r["turns"][2:]]},
            "turns[1].at: needs a time no earlier than turns[0].at",
        ),
        # The server reads a WebVTT voice tag up to its first > and collapses its whitespace.
        (_first_speaker("Priya <priya@acme.example>"), VOICE),
        (_first_speaker("Priya  Shah"), VOICE),
        (_first_speaker("P" * 81), VOICE),
    ],
)
def test_check_refuses_a_malformed_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], edit: Any, message: str
) -> None:
    dataset = _copy(tmp_path)
    _rewrite(dataset, "items.jsonl", lambda rows: [edit(rows[0]), *rows[1:]])
    assert b.main(["check", "--dataset", str(dataset)]) == 1
    assert capsys.readouterr().err.strip() == f"items.jsonl:1: {message}"


def test_an_spdx_licence_with_its_attribution_checks_clean(tmp_path: Path) -> None:
    dataset = _copy(tmp_path)
    licensed = {"licence": "CC-BY-4.0", "attribution": "Acme Example Docs, CC BY 4.0"}
    _rewrite(dataset, "items.jsonl", lambda rows: [{**rows[0], **licensed}, *rows[1:]])
    assert b.main(["check", "--dataset", str(dataset)]) == 0
    assert b.load_dataset(dataset).items["meeting-1"].attribution == licensed["attribution"]


def test_the_gold_version_hashes_both_files_whatever_their_key_order(
    tmp_path: Path, data: b.Dataset
) -> None:
    dataset = _copy(tmp_path)
    _rewrite_gold(dataset, lambda rows: [dict(reversed(list(r.items()))) for r in reversed(rows)])
    assert b.gold_version(dataset) == data.version
    _rewrite_gold(dataset, lambda rows: rows[1:])
    assert b.gold_version(dataset) != data.version


def test_an_origins_items_load_in_said_time_order_whatever_the_time_form(
    data: b.Dataset,
) -> None:
    meeting = data.items["meeting-2"]
    late = dataclasses.replace(meeting, id="late", said_at="2026-03-01T15:00:00.5Z")
    early = dataclasses.replace(meeting, id="early", said_at="2026-03-01T15:00:00Z")
    dataset = b.Dataset({"late": late, "early": early}, (), {}, {}, "")
    assert [it.id for it in dataset.of_origin("meeting")] == ["early", "late"]


# --- quote placement --------------------------------------------------------------------------


def test_a_quote_of_the_second_of_two_turns_by_one_speaker_lands_in_that_turn(
    data: b.Dataset,
) -> None:
    meeting = data.items["meeting-1"]
    assert meeting.turns[2].speaker == meeting.turns[3].speaker  # one server turn holds both
    span = b.place_quote(
        meeting, "Marco will own the release checklist and have it ready by March 10."
    )
    assert span == Span(4, 0, 67)
    checklist = next(g for g in data.gold if g.ref == "m1-checklist")
    assert any(span.overlaps(s) for s in checklist.support)


def test_a_quote_starting_in_a_speaker_label_starts_at_the_turn_and_ends_in_it(
    data: b.Dataset,
) -> None:
    meeting = data.items["meeting-1"]
    assert b.place_quote(meeting, "Priya: Agreed. We ship") == Span(3, 0, 15)
    # The server labels a run of one speaker once and joins its turns with a space; a quote
    # running past its turn is clipped to the turn holding its first character.
    assert b.place_quote(meeting, "March 14. Marco will own") == Span(3, 28, 37)
    assert b.place_quote(meeting, "Priya: Marco will own") is None
    assert b.place_quote(meeting, "Priya:") is None  # a label alone says nothing


def test_a_new_section_labels_the_speaker_again_as_the_server_does() -> None:
    said = (
        b.Turn("Priya", "2026-03-02T15:00:00Z", "We ship on Friday."),
        b.Turn("Priya", "2026-03-02T15:06:00Z", "Marco owns it."),
    )
    meeting = b.DatasetItem("m", "meeting", "", "Call", said[0].at, "synthetic", said)
    assert b.place_quote(meeting, "Priya: Marco owns it.") == Span(2, 0, 14)
    assert b.place_quote(meeting, "Friday. Marco") is None  # a section heading parts them


@pytest.mark.parametrize(
    ("item_id", "quote", "span"),
    [
        ("chat-1", "Lena (16:10 UTC): Noted", Span(2, 0, 5)),
        ("chat-1", "March 14. Lena (16:10 UTC): Noted", Span(1, 44, 53)),
        ("chat-1", "Marco: Confirming", None),
        (
            "email-1",
            "by March 12. Tomas wrote at 2026-03-05T08:30:40Z: Will do.",
            Span(1, 109, 121),
        ),
        ("issue-1", "Lena commented at 2026-03-02T17:00:40Z: Linked", Span(2, 0, 6)),
    ],
)
def test_a_thread_quote_reads_each_message_under_the_label_its_composer_writes(
    data: b.Dataset, item_id: str, quote: str, span: Span | None
) -> None:
    assert b.place_quote(data.items[item_id], quote) == span


def test_a_document_quote_counts_in_the_whole_text_and_matches_its_gold(data: b.Dataset) -> None:
    document = data.items["document-1"]
    span = b.place_quote(document, "  We keep backups\nfor thirty days. ")
    assert span == Span(0, 0, 32)
    backups = next(g for g in data.gold if g.ref == "d1-backups")
    assert any(span.overlaps(s) for s in backups.support)


def test_a_quote_found_nowhere_counts_as_unplaced_and_one_off_the_set_is_dropped(
    data: b.Dataset,
) -> None:
    rows = [
        r for r in SERVED["rows"] if r["memory_id"] in ("mem-ghost", "mem-elsewhere", "mem-rota")
    ]
    mined, unplaced = b.mined_decisions(rows, data)
    assert unplaced == {"issue": 1}
    assert [m.quotes for m in mined] == [
        (("email-1", Span(1, 8, 77)),),  # whitespace collapsed on both sides
        (),
        (),
    ]


def test_served_people_fields_read_as_stated_unless_the_basis_says_nobody_stated_them(
    data: b.Dataset,
) -> None:
    mined = {m.id: m for m in b.mined_decisions(SERVED["rows"], data)[0]}
    assert mined["mem-beta"].maker == "Priya"
    assert mined["mem-quarantine"].maker == "" and mined["mem-quarantine"].owner == "Dev"
    assert str(mined["mem-checklist"].due) == "2026-03-10"


# --- run --------------------------------------------------------------------------------------


class FakeServer:
    """The server's answers the run reads. Ingests finish at once, a push source has work
    pending at its first inspect after its push, and the review queue serves the recorded
    answer in pages, from `fill_at` on the clock and empty before."""

    def __init__(
        self,
        rows: Sequence[dict[str, Any]],
        *,
        clock: ManualClock | None = None,
        fill_at: float = 0.0,
        queued: bool = False,
        pending: bool = False,
        ingest: str = "ready",
        ignored: Mapping[str, list[str]] | None = None,
        mining: bool = True,
        failing: str = "",
        spent: float = 3.3,
    ) -> None:
        self.rows, self.clock, self.fill_at = list(rows), clock, fill_at
        self.queued, self.pending, self.ingest, self.spent = queued, pending, ingest, spent
        self.ignored, self.mining, self.failing = dict(ignored or {}), mining, failing
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.uploads: list[str] = []
        self.pushes: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        self.inspected: set[str] = set()

    async def call(self, op: str, body: dict[str, Any]) -> Any:
        self.calls.append((op, body))
        if op == self.failing:
            raise httpx.ConnectError("connection refused")
        answer = self._answer(op, body)
        if op in self.ignored:
            answer["ignored_args"] = self.ignored[op]
        return answer

    def _answer(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "knowledge.ingest":
            return {"ingestion_id": f"job-{body['source_uri']}", "state": "pending"}
        if op == "knowledge.ingest_status":
            return {"state": self.ingest, "error_code": "parse_failed"}
        if op == "knowledge.source.inspect":
            name = body["name"]
            first = name in self.pushes and name not in self.inspected
            if name in self.pushes:
                self.inspected.add(name)
            counts = {"queued": int(self.queued), "pending": int(first or self.pending)}
            return {"mining": counts} if self.mining else {}
        if op == "decision.review_queue":
            filled = self.clock is None or self.clock.t >= self.fill_at
            rows = self.rows if filled else []
            start = int(body["cursor"] or 0)
            more = start + 4 < len(rows)
            return {"rows": rows[start : start + 4], "next_cursor": str(start + 4) if more else ""}
        if op == "cost.summary":
            models = [{"model": "embedder-1", "embed_tokens": 900, "cost_usd": 0.2}]
            models.append({"model": "miner-1", "embed_tokens": 0, "cost_usd": 3.1})
            return {"total_cost_usd": self.spent, "rows": models}
        return {}

    async def upload(self, ctx: b.RunContext, filename: str, data: bytes) -> dict[str, Any]:
        self.uploads.append(filename)
        return {"upload_id": f"up-{filename}"}

    async def push(
        self, ctx: b.RunContext, source: str, shape: str, docs: Sequence[dict[str, Any]]
    ) -> None:
        self.pushes[source] = (shape, list(docs))


class Refusing:
    async def call(self, op: str, body: dict[str, Any]) -> Any:
        raise AssertionError(f"a dry run called {op}")

    async def upload(self, *args: Any) -> Any:
        raise AssertionError("a dry run uploaded")

    async def push(self, *args: Any) -> Any:
        raise AssertionError("a dry run pushed")


def _run(out: Path, *extra: str) -> list[str]:
    return ["run", "--base-url", "http://loom.example", "--out", str(out), *extra]


def test_a_run_without_paid_prints_the_plan_and_calls_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert b.main(_run(tmp_path / "out"), client=Refusing()) == 0
    plan = capsys.readouterr().out
    assert "dry run: nothing is called" in plan
    assert "meeting: 2 items, 3 gold (2 person-verified); uploads a WebVTT transcript" in plan
    assert "issue: 2 items, 2 gold (2 person-verified); pushes an issue thread" in plan
    assert "until the queue reads the same for 600 s after the uploads are ingested" in plan
    assert not (tmp_path / "out").exists()


SUBJECT = ("--push-subject", "push-service")


@pytest.mark.parametrize(
    ("extra", "token", "message"),
    [
        (SUBJECT, "t", "--paid needs --max-spend-usd above 0"),
        (("--max-spend-usd", "0", *SUBJECT), "t", "--paid needs --max-spend-usd above 0"),
        (("--max-spend-usd", "5", *SUBJECT), "", "--paid needs LOOM_TOKEN"),
        (("--max-spend-usd", "5"), "t", "the chat, email and issue origins need --push-subject"),
    ],
)
def test_a_paid_run_refuses_before_any_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    token: str,
    message: str,
) -> None:
    monkeypatch.setenv("LOOM_TOKEN", token)
    assert b.main(_run(tmp_path / "out", "--paid", *extra), client=Refusing()) == 2
    assert message in capsys.readouterr().err


def test_a_paid_run_of_the_upload_origins_needs_no_push_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    server = FakeServer([r for r in SERVED["rows"] if r["origin"] in ("meeting", "document")])
    monkeypatch.setenv("LOOM_TOKEN", "admin-token")
    args = _run(tmp_path / "out", "--paid", "--max-spend-usd", "5", "--origins", "document,meeting")
    assert b.main(args, client=server) == 0
    assert not any(op == "knowledge.source.worker_assign" for op, _ in server.calls)


def _paid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: Any, *extra: str) -> int:
    monkeypatch.setenv("LOOM_TOKEN", "admin-token")
    args = _run(
        tmp_path / "out",
        "--paid",
        "--max-spend-usd",
        "50",
        "--push-subject",
        "push-service",
        *extra,
    )
    return b.main(args, client=server)


def test_a_paid_run_scores_the_served_decisions_into_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    server = FakeServer(SERVED["rows"])
    assert _paid(tmp_path, monkeypatch, server, "--settle-s", "60") == 0
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert results["miner_model"] == "miner-1"
    assert results["passing"] == []
    origins = results["origins"]
    assert {o: e["state"] for o, e in origins.items()} == {o: "unverified" for o in STRATUM_ORIGINS}
    assert [origins[o]["gold"] for o in STRATUM_ORIGINS] == [3, 2, 2, 2, 2]
    assert [origins[o]["verified"] for o in STRATUM_ORIGINS] == [2, 2, 1, 2, 2]
    assert origins["issue"]["quotes_unplaced"] == 1

    def counts(origin: str, key: str) -> tuple[int, int, str]:
        f = origins[origin]["figures"][key]
        return f["hits"], f["n"], f["state"]

    # The sync decision quotes only gold no person verified: it counts in neither precision
    # nor recall. Two hits are too few for the lower bound to reach the gate.
    assert counts("meeting", "decision_precision") == (2, 2, "fail")
    assert counts("meeting", "decision_recall") == (2, 2, "pass")
    assert counts("meeting", "maker_precision") == (1, 1, "pass")
    # The second beta decision is a split.
    assert counts("chat", "decision_precision") == (1, 2, "fail")
    assert counts("chat", "owner_precision") == (0, 1, "fail")
    # An address's local part names the owner.
    assert counts("email", "owner_precision") == (1, 1, "pass")
    assert counts("email", "decision_recall") == (1, 1, "pass")
    assert counts("email", "lineage_recall") == (0, 0, "fail")
    # A self basis states nobody.
    assert counts("issue", "maker_precision") == (0, 0, "not_measured")
    assert counts("document", "decision_precision") == (2, 3, "fail")
    for o in ("meeting", "chat", "issue"):
        assert counts(o, "lineage_precision") == (2, 2, "pass")
        assert counts(o, "lineage_recall") == (2, 2, "pass")
    f = origins["meeting"]["figures"]["decision_precision"]
    assert f["value"] == 1.0 and f["ci"] == [0.3424, 1.0]
    assert (tmp_path / "out" / "report.md").read_text() == b.render_page(results)
    assert "host" not in json.dumps(results) and "date" not in json.dumps(results)
    # Uploads for meeting and document, a push per thread origin, in said-time order.
    assert server.uploads == ["meeting-1.vtt", "meeting-2.vtt", "document-1.md", "document-2.md"]
    assert {source: shape for source, (shape, _) in server.pushes.items()} == {
        "decision-strata-chat": "chat_thread",
        "decision-strata-email": "email_thread",
        "decision-strata-issue": "issue_thread",
    }
    record = json.loads(server.pushes["decision-strata-email"][1][0]["text"])
    assert record["messages"][0]["from"] == "Lena"
    (first, registered), (last, erased) = server.calls[0], server.calls[-1]
    assert (first, last) == ("namespace.register", "erasure.request")
    assert registered["kind"] == "bench"
    assert erased["scope_type"] == "namespace"
    assert erased["scope_value"] == registered["namespace"]
    assigned = next(body for op, body in server.calls if op == "knowledge.source.worker_assign")
    assert assigned["mining"] == {"daily_budget_usd": 10.0, "quiet_period_s": 0}
    assert assigned["worker_subject"] == "push-service" and assigned["mine_decisions"] is True
    # Every source and setting, and a first queue read, before any item is loaded.
    ops = [op for op, _ in server.calls]
    assert ops.index("decision.review_queue") < ops.index("knowledge.ingest")
    assert ops.count("collection.settings_set") == 1  # one setting for both upload origins
    # Pending sources at 0 s, then a queue that reads the same from 30 s to 90 s.
    assert clock.sleeps == [30] * 3


def test_the_uploads_count_as_mined_once_the_queue_reads_the_same_for_the_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    rows = [r for r in SERVED["rows"] if r["origin"] in ("meeting", "document")]
    # The mining worker fills the queue 90 s after the ingests end: two empty reads 30 s
    # apart agree before it does.
    server = FakeServer(rows, clock=clock, fill_at=clock.t + 90)
    monkeypatch.setenv("LOOM_TOKEN", "admin-token")
    args = _run(tmp_path / "out", "--paid", "--max-spend-usd", "5", "--settle-s", "120")
    assert b.main([*args, "--origins", "meeting,document"], client=server) == 0
    figures = json.loads((tmp_path / "out" / "results.json").read_text())["origins"]
    assert figures["meeting"]["figures"]["decision_recall"]["hits"] == 2
    assert figures["document"]["figures"]["decision_recall"]["hits"] == 2
    assert clock.sleeps == [30] * 7  # empty at 0, 30 and 60 s, filled at 90, the same to 210


def test_a_run_past_its_timeout_is_broken_and_scores_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeServer(SERVED["rows"], pending=True)
    assert _paid(tmp_path, monkeypatch, server, "--timeout-s", "90") == 2
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert results["state"] == "broken" and results["reason"] == "timeout"
    assert {e["state"] for e in results["origins"].values()} == {"broken"}
    assert all(e["figures"] == {} for e in results["origins"].values())
    assert results["passing"] == []
    assert "broken (timeout)" in capsys.readouterr().err
    assert [op for op, _ in server.calls].count("decision.review_queue") == 1  # the setup read
    assert server.calls[-1][0] == "erasure.request"


def test_a_source_queued_past_its_budget_breaks_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    server = FakeServer(SERVED["rows"], queued=True)
    assert _paid(tmp_path, monkeypatch, server, "--origins", "chat") == 2
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert results["reason"] == "budget"
    assert results["origins"]["chat"]["state"] == "broken"
    assert results["origins"]["meeting"]["state"] == "not_run"


def test_a_namespace_spending_past_the_cap_breaks_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    server = FakeServer(SERVED["rows"], spent=50.01)
    assert _paid(tmp_path, monkeypatch, server) == 2  # the cap is 50
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert (results["state"], results["reason"]) == ("broken", "budget")
    assert all(e["figures"] == {} for e in results["origins"].values())
    assert server.calls[-1][0] == "erasure.request"


@pytest.mark.parametrize(
    ("served_as", "origins", "said"),
    [
        ("document", ALL, "decision mem-rota is served as document, mined from email item email-1"),
        ("recorded", ALL, "decision mem-rota is served as recorded, which the run did not load"),
        (
            "email",
            "meeting,chat",
            "decision mem-rota is served as email, which the run did not load",
        ),
    ],
)
def test_a_decision_served_under_another_origin_than_its_item_breaks_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clock: ManualClock,
    served_as: str,
    origins: str,
    said: str,
) -> None:
    # Precision counts under the served origin: email decisions served as another origin
    # would leave email's precision unmeasured and add to the other's. The server serves the
    # loaded origins' decisions and the email ones, under `served_as`.
    rows = [
        {**r, "origin": served_as} if r["origin"] == "email" else r
        for r in SERVED["rows"]
        if r["origin"] in (*origins.split(","), "email")
    ]
    server = FakeServer(rows)
    assert _paid(tmp_path, monkeypatch, server, "--origins", origins) == 2
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert (results["state"], results["reason"], results["passing"]) == ("broken", "origin", [])
    assert all(e["figures"] == {} for e in results["origins"].values())
    assert said in capsys.readouterr().err
    assert server.calls[-1][0] == "erasure.request"


def test_a_decision_whose_own_quote_does_not_place_keeps_the_origin_of_its_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # Only mem-beta's chat and issue quotes place; it was still mined from meeting-1.
    rows = [
        {**r, "quote": {**r["quote"], "text": "We ship the beta ... on March 14."}}
        if r["memory_id"] == "mem-beta"
        else r
        for r in SERVED["rows"]
    ]
    assert _paid(tmp_path, monkeypatch, FakeServer(rows), "--settle-s", "60") == 0
    meeting = json.loads((tmp_path / "out" / "results.json").read_text())["origins"]["meeting"]
    assert meeting["quotes_unplaced"] == 1
    assert meeting["figures"]["decision_precision"]["hits"] == 2


def test_a_paid_run_pairs_a_decision_with_verified_gold_before_unverified_gold_quoted_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    dataset = _copy(tmp_path)
    _rewrite_gold(
        dataset,
        lambda rows: [
            {**r, "provenance": "unverified"} if r["ref"] == "m1-checklist" else r for r in rows
        ],
    )
    # Two quotes on the unverified checklist decision, one on the verified beta decision.
    row = {
        "memory_id": "mem-both",
        "origin": "meeting",
        "version": 1,
        "item": {"title": "Beta planning call", "source_uri": "meeting-1"},
        "quote": {"text": "Marco will own the release checklist"},
        "more_quotes": [{"text": "have it ready by March 10."}, {"text": "We ship the beta"}],
        "decision_maker": "Priya",
        "decision_maker_basis": "stated",
    }
    server = FakeServer([row])
    assert (
        _paid(tmp_path, monkeypatch, server, "--origins", "meeting", "--dataset", str(dataset)) == 0
    )
    figures = json.loads((tmp_path / "out" / "results.json").read_text())["origins"]["meeting"]
    counts = {key: (f["hits"], f["n"]) for key, f in figures["figures"].items()}
    # Paired with the beta decision: recalled, with its maker judged.
    assert counts["decision_precision"] == counts["decision_recall"] == (1, 1)
    assert counts["maker_precision"] == (1, 1)


@pytest.mark.parametrize(
    ("server", "origin", "message"),
    [
        (
            FakeServer([], ignored={"collection.settings_set": ["mine_uploads"]}),
            "meeting",
            "collection.settings_set does not serve mine_uploads",
        ),
        (
            FakeServer([], ignored={"knowledge.source.worker_assign": ["mining"]}),
            "chat",
            "knowledge.source.worker_assign does not serve mining",
        ),
        (FakeServer([], mining=False), "email", "knowledge.source.inspect serves no mining counts"),
        (
            FakeServer([], ignored={"decision.review_queue": ["include_quotes"]}),
            "document",
            "decision.review_queue does not serve include_quotes",
        ),
    ],
)
def test_a_server_that_ignores_what_the_run_sends_refuses_it_before_any_item_loads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clock: ManualClock,
    server: FakeServer,
    origin: str,
    message: str,
) -> None:
    assert _paid(tmp_path, monkeypatch, server, "--origins", origin) == 2
    assert message in capsys.readouterr().err
    assert server.uploads == [] and server.pushes == {}
    assert server.calls[-1][0] == "erasure.request"
    assert not (tmp_path / "out" / "results.json").exists()


@pytest.mark.parametrize(
    ("server", "reason", "said"),
    [
        (
            FakeServer(SERVED["rows"], failing="knowledge.ingest_status"),
            "error",
            "a request failed: connection refused",
        ),
        (
            FakeServer(SERVED["rows"], ingest="failed"),
            "ingest",
            "the ingest of item meeting-1 failed: parse_failed",
        ),
    ],
)
def test_a_failed_request_or_ingest_after_setup_breaks_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clock: ManualClock,
    server: FakeServer,
    reason: str,
    said: str,
) -> None:
    assert _paid(tmp_path, monkeypatch, server, "--origins", "meeting") == 2
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert results["state"] == "broken" and results["reason"] == reason
    assert results["origins"]["meeting"]["figures"] == {}
    assert said in capsys.readouterr().err
    assert server.calls[-1][0] == "erasure.request"


def test_a_kept_run_registers_a_namespace_the_idle_gc_leaves_and_erases_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    server = FakeServer([r for r in SERVED["rows"] if r["origin"] == "chat"])
    assert _paid(tmp_path, monkeypatch, server, "--origins", "chat", "--keep") == 0
    op, registered = server.calls[0]
    assert op == "namespace.register" and registered["kind"] == "memory"
    assert not any(op == "erasure.request" for op, _ in server.calls)


@pytest.mark.parametrize(
    ("push_token", "message"),
    [
        ("", "the chat, email and issue origins need LOOM_PUSH_TOKEN"),
        ("push-token", "push with the SDK's push session, which does not import"),
    ],
)
def test_a_paid_push_run_refuses_without_a_push_token_or_an_sdk_that_imports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    push_token: str,
    message: str,
) -> None:
    find_spec = importlib.util.find_spec

    def missing_sdk(name: str, package: str | None = None) -> Any:
        if name.partition(".")[0] == "loom":
            raise ModuleNotFoundError(f"No module named {name.partition('.')[0]!r}")
        return find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", missing_sdk)
    monkeypatch.setenv("LOOM_TOKEN", "admin-token")
    monkeypatch.setenv("LOOM_PUSH_TOKEN", push_token)
    args = _run(tmp_path / "out", "--paid", "--max-spend-usd", "5", *SUBJECT, "--origins", "chat")
    assert b.main(args) == 2
    assert message in capsys.readouterr().err


def test_the_http_client_retries_a_5xx_and_waits_out_a_rate_limited_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(201, json={"upload_id": "up-1"}),
        httpx.Response(503),
        httpx.Response(200, json={"ingestion_id": "job-1"}),
    ]
    seen: list[httpx.Request] = []
    waits: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answers.pop(0)

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_http.asyncio, "sleep", wait)
    ctx = b.RunContext("acme", "bench-ns", ("meeting",), 5.0, "", date(2026, 3, 2))

    async def run() -> tuple[dict[str, Any], Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = b.HttpClient(http, "http://loom.example", "admin-token", "")
            upload = await client.upload(ctx, "meeting-1.vtt", b"WEBVTT\n")
            return upload, await client.call("knowledge.ingest", {"upload_id": "up-1"})

    assert asyncio.run(run()) == ({"upload_id": "up-1"}, {"ingestion_id": "job-1"})
    assert waits == [2.0, _http.backoff_5xx_s(0)]
    assert seen[1].content == b"WEBVTT\n" and seen[1].url.params["filename"] == "meeting-1.vtt"
    assert seen[1].headers["authorization"] == "Bearer admin-token"


def test_webvtt_times_each_turn_from_the_first_with_its_speaker(data: b.Dataset) -> None:
    vtt = b.webvtt(data.items["meeting-2"]).decode()
    assert vtt.splitlines()[:6] == [
        "WEBVTT",
        "",
        "1",
        "00:00:00.000 --> 00:00:40.000",
        "<v Tomas>Should we keep the weekly sync on Mondays?",
        "",
    ]
    assert "00:01:20.000 --> 00:01:25.000" in vtt


def test_the_bench_layout_of_a_meeting_is_the_server_layout_of_its_uploaded_webvtt(
    data: b.Dataset,
) -> None:
    # Quotes place in the layout of `_cues`: it must be what the server lays out from the
    # uploaded file, its speakers and cue times, and so its sections, included.
    said = (
        b.Turn("Priya", "2026-03-02T15:00:00.250Z", "We ship   on Friday."),
        b.Turn("Priya", "2026-03-02T15:05:00.250Z", "Marco owns it."),
        b.Turn("Marco", "2026-03-02T15:05:01.500Z", "Agreed."),
    )
    sectioned = b.DatasetItem("m", "meeting", "", "Call", said[0].at, "synthetic", said)
    for item in (*data.of_origin("meeting"), sectioned):
        served = layout_transcript(parse_vtt(b.webvtt(item).decode())).text
        bench = layout_transcript(b._cues(item)).text
        assert " ".join(served.split()) == " ".join(bench.split()), item.id
    assert "# 05:00" in served  # the sectioned meeting has its second section


def test_webvtt_escapes_its_text_so_the_server_reads_it_back_unchanged() -> None:
    said = (b.Turn("Priya", "2026-03-02T15:00:00Z", "Ship <v2> & tell R&D"),)
    meeting = b.DatasetItem("m", "meeting", "", "Call", said[0].at, "synthetic", said)
    assert [e.text for e in parse_vtt(b.webvtt(meeting).decode())] == [said[0].text]


# --- gate and the committed files -------------------------------------------------------------


def _paths(tmp_path: Path, released: str = "()") -> b.Paths:
    paths = b.Paths(
        result=tmp_path / "decision-strata.json",
        page=tmp_path / "decision-strata.md",
        origins=tmp_path / "decision_origins.py",
    )
    shutil.copy(b.Paths().result, paths.result)
    shutil.copy(b.Paths().page, paths.page)
    line = "RELEASED_DEFAULT_ORIGINS: Final[tuple[str, ...]] = "
    paths.origins.write_text(
        b.Paths().origins.read_text().replace(f"{line}()", f"{line}{released}")
    )
    return paths


def _results(tmp_path: Path, data: b.Dataset, **states: str) -> Path:
    mined, unplaced = b.mined_decisions(SERVED["rows"], data)
    results = b.score(data, STRATUM_ORIGINS, mined, unplaced, "miner-1")
    for origin, state in states.items():
        results["origins"][origin]["state"] = state
    results["passing"] = [o for o in STRATUM_ORIGINS if results["origins"][o]["state"] == "pass"]
    path = tmp_path / "results.json"
    path.write_text(b.dump_json(results))
    return path


def test_gate_fails_when_a_released_default_origin_fails_unless_it_is_dropped(
    tmp_path: Path, data: b.Dataset, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path, '("meeting", "chat")')
    results = _results(tmp_path, data, meeting="pass", chat="fail")
    assert b.main(["gate", "--results", str(results)], paths=paths) == 1
    assert capsys.readouterr().err.splitlines() == [
        "origin chat is a released default origin and fails the gate:"
        " decision precision lower bound 0.095 below 0.85"
    ]
    assert b.main(["gate", "--results", str(results), "--drop", "chat"], paths=paths) == 0
    assert b.released_origins(paths.origins) == ("meeting", "chat")  # without --write nothing moves


def test_gate_write_commits_the_result_the_page_and_the_released_origins(
    tmp_path: Path, data: b.Dataset
) -> None:
    paths = _paths(tmp_path, '("chat",)')
    results = _results(tmp_path, data, meeting="pass", document="pass", chat="fail")
    assert (
        b.main(["gate", "--results", str(results), "--write", "--drop", "chat"], paths=paths) == 0
    )
    assert b.released_origins(paths.origins) == ("meeting", "document")
    assert (
        'RELEASED_DEFAULT_ORIGINS: Final[tuple[str, ...]] = ("meeting", "document")\n'
        in paths.origins.read_text()
    )
    committed = json.loads(paths.result.read_text())
    assert committed["passing"] == ["meeting", "document"]
    assert committed["origins"]["chat"]["state"] == "fail"
    assert paths.page.read_text() == b.render_page(committed)
    assert b.main(["--check-doc"], paths=paths) == 0
    results = _results(tmp_path, data, meeting="pass")
    assert (
        b.main(["gate", "--results", str(results), "--write", "--drop", "document"], paths=paths)
        == 0
    )
    assert (
        'RELEASED_DEFAULT_ORIGINS: Final[tuple[str, ...]] = ("meeting",)\n'
        in paths.origins.read_text()
    )


def test_gate_refuses_a_broken_run_and_a_missing_tuple_line(
    tmp_path: Path, data: b.Dataset
) -> None:
    paths = _paths(tmp_path)
    broken = tmp_path / "broken.json"
    broken.write_text(b.dump_json(b.broken_results(data, ("meeting",), "timeout")))
    assert b.main(["gate", "--results", str(broken), "--write"], paths=paths) == 1
    paths.origins.write_text('STRATUM_ORIGINS = ("meeting",)\n')
    assert b.main(["gate", "--results", str(_results(tmp_path, data))], paths=paths) == 2


@pytest.mark.parametrize(
    "released", ['("meeting"', "STRATUM_ORIGINS[:1]", '"meeting"', '("meeting", "fax")']
)
def test_gate_refuses_a_released_line_that_is_not_a_tuple_of_stratum_origins(
    tmp_path: Path, data: b.Dataset, capsys: pytest.CaptureFixture[str], released: str
) -> None:
    paths = _paths(tmp_path, released)
    assert b.main(["gate", "--results", str(_results(tmp_path, data))], paths=paths) == 2
    assert capsys.readouterr().err.strip() == (
        "decision_origins.py: RELEASED_DEFAULT_ORIGINS needs a tuple of stratum origins"
    )


def test_release_check_holds_the_committed_result_to_the_dataset_and_the_tuple(
    tmp_path: Path, data: b.Dataset, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    assert b.main(["release-check"], paths=paths) == 1  # nothing has run on this gold
    assert capsys.readouterr().out.splitlines() == [
        f"gold version none is not the dataset's {data.version}"
    ]
    results = _results(tmp_path, data, meeting="pass")
    assert b.main(["gate", "--results", str(results), "--write"], paths=paths) == 0
    assert b.main(["release-check"], paths=paths) == 0
    paths.origins.write_text(paths.origins.read_text().replace('("meeting",)', "()"))
    capsys.readouterr()
    assert b.main(["release-check"], paths=paths) == 1
    assert capsys.readouterr().out.splitlines() == [
        "passing ['meeting'] is not the released default origins []"
    ]


def test_check_doc_fails_after_an_edit_to_the_committed_result(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    assert b.main(["--check-doc"], paths=paths) == 0
    committed = json.loads(paths.result.read_text())
    committed["origins"]["meeting"]["gold"] = 7
    paths.result.write_text(b.dump_json(committed))
    assert b.main(["--check-doc"], paths=paths) == 1
    assert b.main(["--write-doc"], paths=paths) == 0
    assert b.main(["--check-doc"], paths=paths) == 0

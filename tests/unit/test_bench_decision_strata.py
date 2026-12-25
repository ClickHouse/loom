"""bench/decision_strata.py: the free check, the dry and the paid run against a fake server,
quote placement, the gate with its committed files, and the generated page."""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from bench import decision_strata as b
from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain.decision_strata import Span
from tests.unit.clock_fake import ManualClock

FIXTURE = b.DATASET
SERVED = json.loads((FIXTURE / "served.json").read_text())
ALL = ",".join(STRATUM_ORIGINS)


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


def _rewrite_gold(dataset: Path, edit: Any) -> None:
    rows = [json.loads(line) for line in (dataset / "gold.jsonl").read_text().splitlines()]
    rows = edit(rows)
    (dataset / "gold.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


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


def test_the_gold_version_hashes_both_files_whatever_their_key_order(
    tmp_path: Path, data: b.Dataset
) -> None:
    dataset = _copy(tmp_path)
    _rewrite_gold(dataset, lambda rows: [dict(reversed(list(r.items()))) for r in reversed(rows)])
    assert b.gold_version(dataset) == data.version
    _rewrite_gold(dataset, lambda rows: rows[1:])
    assert b.gold_version(dataset) != data.version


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
    # One running past its turn is clipped to the turn holding its first character.
    assert b.place_quote(meeting, "March 14.\nPriya: Marco will own") == Span(3, 28, 37)
    assert b.place_quote(meeting, "Priya:") is None  # a label alone says nothing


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
    """The server's answers the run reads: ingests finish at once, each push source has work
    pending at its first inspect, and the review queue serves the recorded answer in pages."""

    def __init__(
        self, rows: Sequence[dict[str, Any]], *, queued: bool = False, pending: bool = False
    ) -> None:
        self.rows, self.queued, self.pending = list(rows), queued, pending
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.uploads: list[str] = []
        self.pushes: dict[str, list[dict[str, Any]]] = {}
        self.inspected: set[str] = set()

    async def call(self, op: str, body: dict[str, Any]) -> Any:
        self.calls.append((op, body))
        if op == "knowledge.ingest":
            return {"ingestion_id": f"job-{body['source_uri']}", "state": "pending"}
        if op == "knowledge.ingest_status":
            return {"state": "ready"}
        if op == "knowledge.source.inspect":
            first = body["name"] not in self.inspected
            self.inspected.add(body["name"])
            return {"mining": {"queued": int(self.queued), "pending": int(first or self.pending)}}
        if op == "decision.review_queue":
            start = int(body["cursor"] or 0)
            more = start + 4 < len(self.rows)
            return {
                "rows": self.rows[start : start + 4],
                "next_cursor": str(start + 4) if more else "",
            }
        if op == "cost.summary":
            models = [{"model": "embedder-1", "embed_tokens": 900, "cost_usd": 0.2}]
            models.append({"model": "miner-1", "embed_tokens": 0, "cost_usd": 3.1})
            return {"total_cost_usd": 3.3, "rows": models}
        return {}

    async def upload(self, ctx: b.RunContext, filename: str, data: bytes) -> dict[str, Any]:
        self.uploads.append(filename)
        return {"upload_id": f"up-{filename}"}

    async def push(
        self, ctx: b.RunContext, source: str, shape: str, docs: Sequence[dict[str, Any]]
    ) -> None:
        self.pushes[f"{source}:{shape}"] = list(docs)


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
    assert "meeting: 2 items, 3 gold (1 person-verified); uploads a WebVTT transcript" in plan
    assert "issue: 2 items, 2 gold (0 person-verified); pushes an issue thread" in plan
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
    assert _paid(tmp_path, monkeypatch, server) == 0
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert results["miner_model"] == "miner-1"
    assert results["passing"] == []
    origins = results["origins"]
    assert {o: e["state"] for o, e in origins.items()} == {o: "unverified" for o in STRATUM_ORIGINS}
    assert [origins[o]["gold"] for o in STRATUM_ORIGINS] == [3, 2, 2, 2, 2]
    assert origins["issue"]["quotes_unplaced"] == 1

    def counts(origin: str, key: str) -> tuple[int, int, str]:
        f = origins[origin]["figures"][key]
        return f["hits"], f["n"], f["state"]

    # Three hits are too few for the lower bound to reach the gate.
    assert counts("meeting", "decision_precision") == (3, 3, "fail")
    assert counts("meeting", "maker_precision") == (2, 2, "pass")
    # The second beta decision is a split.
    assert counts("chat", "decision_precision") == (1, 2, "fail")
    assert counts("chat", "owner_precision") == (0, 1, "fail")
    # An address's local part names the owner.
    assert counts("email", "owner_precision") == (1, 1, "pass")
    assert counts("email", "decision_recall") == (1, 2, "fail")
    assert counts("email", "lineage_recall") == (0, 0, "fail")
    # A self basis states nobody.
    assert counts("issue", "maker_precision") == (0, 0, "not_measured")
    assert counts("document", "decision_precision") == (2, 3, "fail")
    for o in ("meeting", "chat", "issue"):
        assert counts(o, "lineage_precision") == (2, 2, "pass")
        assert counts(o, "lineage_recall") == (2, 2, "pass")
    f = origins["meeting"]["figures"]["decision_precision"]
    assert f["value"] == 1.0 and f["ci"] == [0.4385, 1.0]
    assert (tmp_path / "out" / "report.md").read_text() == b.render_page(results)
    assert "host" not in json.dumps(results) and "date" not in json.dumps(results)
    # Uploads for meeting and document, a push per thread origin, in said-time order.
    assert server.uploads == ["meeting-1.vtt", "meeting-2.vtt", "document-1.md", "document-2.md"]
    assert sorted(server.pushes) == [
        "decision-strata-chat:chat_thread",
        "decision-strata-email:email_thread",
        "decision-strata-issue:issue_thread",
    ]
    record = json.loads(server.pushes["decision-strata-email:email_thread"][0]["text"])
    assert record["messages"][0]["from"] == "Lena"
    (first, registered), (last, erased) = server.calls[0], server.calls[-1]
    assert (first, last) == ("namespace.register", "erasure.request")
    assert erased["scope_type"] == "namespace"
    assert erased["scope_value"] == registered["namespace"]
    assigned = next(body for op, body in server.calls if op == "knowledge.source.worker_assign")
    assert assigned["mining"] == {"daily_budget_usd": 10.0, "quiet_period_s": 0}
    assert assigned["worker_subject"] == "push-service" and assigned["mine_decisions"] is True
    assert clock.sleeps == [30, 30]  # pending sources, then two reads of the queue that agree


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
    assert not any(op == "decision.review_queue" for op, _ in server.calls)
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


def test_gate_fails_when_an_origin_on_by_default_fails_unless_it_is_dropped(
    tmp_path: Path, data: b.Dataset, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path, '("meeting", "chat")')
    results = _results(tmp_path, data, meeting="pass", chat="fail")
    assert b.main(["gate", "--results", str(results)], paths=paths) == 1
    assert capsys.readouterr().err.splitlines() == [
        "origin chat is on by default and fails the gate:"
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

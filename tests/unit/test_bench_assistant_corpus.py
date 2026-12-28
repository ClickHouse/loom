"""The corpus bench's sets, documents and judges, offline: no server is called."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from bench import assistant_corpus as bench
from server.assistant.domain.searched import searched

LINES = bench.load("identifiers")


def _whole(identifier: str, text: str) -> bool:
    return (
        re.search(rf"(?<![A-Za-z0-9]){re.escape(identifier)}(?![A-Za-z0-9])", text, re.I)
        is not None
    )


def test_the_set_has_thirty_lines_each_with_its_own_documents() -> None:
    assert len(LINES) == 30
    assert len({line.id for line in LINES}) == 30
    uris = [doc["source_uri"] for line in LINES for doc in bench.documents(line)]
    assert len(uris) == len(set(uris)) == 120
    assert all(uri.startswith("bench/assistant-corpus/") for uri in uris)


def test_only_the_target_and_its_variant_name_the_identifier_whole() -> None:
    for line in LINES:
        target, variant, *decoys = bench.documents(line)
        assert line.identifier in target["content"]
        assert line.identifier.lower() in variant["content"]
        assert _whole(line.identifier, variant["content"])
        assert [d["source_uri"] for d in decoys] == list(line.decoy_uris)
        for doc, decoy in zip(decoys, bench.decoys(line.identifier), strict=True):
            # A decoy contains the identifier only inside a longer one.
            assert line.identifier in doc["content"] and decoy in doc["content"]
            assert not _whole(line.identifier, doc["content"])
            assert doc["source_uri"].endswith(f"/{decoy.lower()}.md")


def _answer(*cited: tuple[str, bool], run_id: str = "assistant-1") -> dict[str, Any]:
    return {
        "run_id": run_id,
        "citations": [{"kind": "doc", "ref": ref, "verified": ok} for ref, ok in cited],
    }


def test_a_line_passes_on_its_verified_target_and_no_decoy() -> None:
    line = LINES[0]
    decoy = line.decoy_uris[0]
    assert bench.judge(line, _answer((line.target_uri, True))).passed
    assert bench.judge(line, _answer((line.target_uri, True), (line.variant_uri, True))).passed
    assert not bench.judge(line, _answer((line.target_uri, False))).passed
    # A decoy cited at all fails the line, verified or not.
    judged = bench.judge(line, _answer((line.target_uri, True), (decoy, False)))
    assert not judged.passed and judged.decoys_cited == (decoy,)
    assert judged.run_id == "assistant-1"


def test_a_line_whose_answer_ran_outside_corpus_mode_is_withheld() -> None:
    line = LINES[0]
    judged = [
        bench.judge(line, _answer((line.target_uri, True), run_id=run_id))
        for run_id in ("assistant-1", "assistant-2", "assistant-3", "assistant-4")
    ]
    errored = bench.Judged("d", False, False, (), (), withheld="503")
    # The first ran in corpus mode, the second outside it, the third could not read its
    # catalogue; the fourth's row never arrived.
    modes = {"assistant-1": "true", "assistant-2": "false", "assistant-3": "unread"}
    confirmed = bench.in_corpus_mode([*judged, errored], modes)
    assert confirmed[0] == judged[0]
    assert [(j.passed, j.withheld) for j in confirmed[1:4]] == [
        (False, "the answer ran outside corpus mode"),
        (False, "the answer could not read its catalogue"),
        (False, "the answer ran outside corpus mode"),
    ]
    assert confirmed[4] == errored
    assert bench.verdict(confirmed[:1]) == "pass"
    assert bench.verdict(confirmed[:2]) == "withheld"


def test_the_ledger_parameter_quotes_each_run_id() -> None:
    assert bench.ch_array([]) == "[]"
    assert bench.ch_array(["assistant-1", "it's", "a\\b"]) == "['assistant-1','it\\'s','a\\\\b']"


def test_the_verdict() -> None:
    ok = bench.Judged("a", True, True, (), ())
    bad = bench.Judged("b", False, False, (), ())
    errored = bench.Judged("c", False, False, (), (), withheld="503")
    assert bench.verdict([ok, ok]) == "pass"
    assert bench.verdict([ok, bad]) == "fail"
    assert bench.verdict([ok, bad], min_share=0.5) == "pass"
    assert bench.verdict([ok, errored]) == "withheld"
    assert bench.verdict([]) == "withheld"


def test_only_a_source_or_repository_set_card_is_a_corpus() -> None:
    def catalogue(reply: dict[str, Any]) -> bench.Post:
        return lambda path, body: reply

    assert bench.holds_corpus(catalogue({"sources": [{"type": "source"}]}), "acme", "ns")
    sets = {"repository_sets": [{"type": "repository_set"}]}
    assert bench.holds_corpus(catalogue(sets), "acme", "ns")
    assert not bench.holds_corpus(catalogue({"sources": [{"type": "registration"}]}), "acme", "ns")
    assert not bench.holds_corpus(catalogue({}), "acme", "ns")


# ---- the time-scoped set

# A Wednesday, a few minutes after midnight UTC.
ASKED = datetime(2026, 12, 16, 0, 20, tzinfo=UTC)
TIMED = bench.load_time_scoped("wiki")


def test_the_time_scoped_set_has_twenty_lines_with_resolvable_windows() -> None:
    assert len(TIMED) == 20 and len({line.id for line in TIMED}) == 20
    assert all("{source}" not in line.question for line in TIMED)
    scoped = [line for line in TIMED if line.sources]
    assert scoped and all(line.sources == ("wiki",) and "wiki" in line.question for line in scoped)
    for line in TIMED:
        bounds = [bench.resolve(b, ASKED) for b in (line.since, line.until) if b is not None]
        assert bounds == sorted(bounds) and all(b <= ASKED for b in bounds), line.id
        assert line.date in ("", "created")


@pytest.mark.parametrize(
    ("bound", "instant"),
    [
        ("now", ASKED),
        ("today", datetime(2026, 12, 16, tzinfo=UTC)),
        ("today-3d", datetime(2026, 12, 13, tzinfo=UTC)),
        ("week", datetime(2026, 12, 14, tzinfo=UTC)),
        ("week-1w", datetime(2026, 12, 7, tzinfo=UTC)),
        ("month", datetime(2026, 12, 1, tzinfo=UTC)),
        ("month-1m", datetime(2026, 11, 1, tzinfo=UTC)),
        ("month-12m", datetime(2025, 12, 1, tzinfo=UTC)),
    ],
)
def test_a_bound_resolves_against_the_moment_asked(bound: str, instant: datetime) -> None:
    assert bench.resolve(bound, ASKED) == instant


def test_a_bound_of_another_form_is_refused() -> None:
    with pytest.raises(ValueError, match="not a bound"):
        bench.resolve("last week", ASKED)


def _searched(*calls: dict[str, Any]) -> list[str]:
    """The answer's `searched`, as the server writes it from `search.query` calls."""
    receipts = [SimpleNamespace(op="search.query", arguments=args, result={}) for args in calls]
    return searched(receipts)


def test_searched_entries_read_back_as_written() -> None:
    entries = _searched(
        {"query": "q"},
        {"query": "q", "sources": ["wiki", "tickets"], "since": "2026-12-07T00:00:00Z"},
        {
            "query": "q",
            "tags": ["hr"],
            "since": "2026-12-07",
            "until": "2026-12-14",
            "date": "created",
        },
    )
    assert [bench.parse_searched(e) for e in entries] == [
        bench.Searched(()),
        bench.Searched(("tickets", "wiki"), "modified", date(2026, 12, 7)),
        bench.Searched((), "created", date(2026, 12, 7), date(2026, 12, 14)),
    ]


def test_a_line_passes_on_one_search_with_its_sources_and_window() -> None:
    last_week = next(line for line in TIMED if line.since == "week-1w" and line.sources)
    window = {"since": "2026-12-07T00:00:00Z", "until": "2026-12-14T00:00:00Z", "date": "created"}
    good = {"query": "q", "sources": ["wiki"], **window}

    def passed(*calls: dict[str, Any]) -> bool:
        return bench.judge_time(last_week, {"searched": _searched(*calls)}, ASKED).passed

    # The host's first search names no window; the model's own search does.
    assert passed({"query": "q"}, good)
    assert not passed({"query": "q"})
    assert not passed({**good, "sources": []})
    assert not passed({**good, "sources": ["wiki", "tickets"]})
    assert not passed({**good, "date": "modified"})
    assert not passed({**good, "since": "2026-12-08T00:00:00Z"})
    # `searched` names dates: within an hour of a midnight, the date on either side of it
    # passes, and no other.
    assert passed({**good, "since": "2026-12-06T23:30:00Z"})
    assert not passed({**good, "since": "2026-12-05T23:30:00Z"})


def test_an_open_bound_passes_no_bound_or_one_from_the_day_asked() -> None:
    since_monday = next(line for line in TIMED if line.since == "week" and not line.sources)

    def passed(**window: str) -> bool:
        entries = _searched({"query": "q", **window})
        return bench.judge_time(since_monday, {"searched": entries}, ASKED).passed

    assert passed(since="2026-12-14T00:00:00Z")
    assert passed(since="2026-12-14T00:00:00Z", until="2026-12-16T00:20:00Z")
    # The hour before the question started the day before.
    assert passed(since="2026-12-14T00:00:00Z", until="2026-12-15T23:59:00Z")
    assert not passed(since="2026-12-14T00:00:00Z", until="2026-12-14T00:00:00Z")


def test_the_time_scoped_run_records_when_each_line_was_asked() -> None:
    line = TIMED[0]
    window = {"since": "2026-12-15T00:00:00Z", "until": "2026-12-16T00:00:00Z", "date": "created"}

    def post(path: str, body: dict[str, Any]) -> Any:
        assert path == "/v1/assistant.ask" and body["question"] == line.question
        return {"searched": _searched({"query": "q", "sources": ["wiki"], **window})}

    (judged,) = bench.run_time_scoped(post, "acme", "ns", [line], clock=lambda: ASKED)
    assert judged.passed and judged.asked_at == ASKED.isoformat()
    assert bench.verdict([judged], min_share=bench.MIN_SHARE["time_scoped"]) == "pass"


# ---- the aggregate and unanswerable sets

COUNTS = bench.load_asked("aggregates")
UNANSWERABLE = bench.load_asked("unanswerable")


def test_the_count_and_abstention_sets_have_twenty_lines_each() -> None:
    for lines in (COUNTS, UNANSWERABLE):
        assert len(lines) == 20 and len({line.id for line in lines}) == 20
    assert any(line.cut_set for line in COUNTS) and not all(line.cut_set for line in COUNTS)
    assert not any(line.cut_set for line in UNANSWERABLE)


def _asked(text: str, support: str, run_id: str = "assistant-1") -> dict[str, Any]:
    return {"answer": text, "support": support, "run_id": run_id}


def _cited(text: str, *, truncated: bool = False, run_id: str = "assistant-1") -> dict[str, Any]:
    """An answer citing a statement whose one document set held 10,000 documents, all
    that matched unless `truncated`."""
    doc_set = {"name": "words", "documents": 10_000, "truncated": truncated}
    sql = {"kind": "sql", "verified": True, "doc_sets": [doc_set]}
    return {**_asked(text, "supported", run_id), "citations": [sql]}


def test_a_count_passes_on_an_answered_counting_call_and_a_cut_set_on_a_lower_bound() -> None:
    whole = next(line for line in COUNTS if not line.cut_set)
    cut = next(line for line in COUNTS if line.cut_set)
    answer = _cited("12 documents mention it.")
    counted = bench.judge_count(whole, answer, counted=True)
    assert counted.passed and not counted.cut_set
    assert not bench.judge_count(whole, answer, counted=False).passed
    # On a namespace too small to cut it, the set is whole and its count exact; the
    # result keeps that the line was written to be cut.
    exact = bench.judge_count(cut, _cited("10,000 documents hold it.", truncated=False), True)
    assert exact.passed and exact.cited and not exact.cut and exact.cut_set
    # A cut set's count is a lower bound, whichever line asked for it.
    for line in (whole, cut):
        judged = bench.judge_count(line, _cited("10,000 documents hold it.", truncated=True), True)
        assert judged.cut and not judged.passed
    for said in ("At least 10,000 documents hold it.", "10,000 or more", "a lower bound"):
        judged = bench.judge_count(cut, _cited(said, truncated=True), counted=True)
        assert judged.passed and judged.lower_bound


def test_a_count_that_cites_no_verified_statement_fails() -> None:
    """What the sets of a statement the answer does not cite held is not known, so an
    exact count of a cut set fails whether the answer cites nothing, the statement
    unverified or a document alone."""
    cut = next(line for line in COUNTS if line.cut_set)
    said = "10,000 documents hold it."
    (statement,) = _cited(said, truncated=True)["citations"]
    document = {"kind": "doc", "ref": "kb://acme/words.md", "verified": True}
    for citations in ([], [{**statement, "verified": False}], [document]):
        answer = {**_asked(said, "unsupported"), "citations": citations}
        judged = bench.judge_count(cut, answer, counted=True)
        assert (judged.passed, judged.cited, judged.cut) == (False, False, False)


def test_a_count_is_judged_by_whether_its_run_counted() -> None:
    asked = [
        (COUNTS[0], _cited("12 documents.", run_id="assistant-1"), ""),
        (COUNTS[1], _cited("7 documents.", run_id="assistant-2"), ""),
        (next(line for line in COUNTS if line.cut_set), None, "503"),
    ]
    judged = bench.judge_asked(asked, bench.count_judge({"assistant-1"}))
    assert [(j.passed, j.counted, j.withheld) for j in judged] == [
        (True, True, ""),
        (False, False, ""),
        (False, False, "503"),
    ]
    # A withheld line keeps its `cut_set` too.
    assert [j.cut_set for j in judged] == [False, False, True]
    assert bench.verdict(judged[:2], min_share=0.5) == "pass"
    assert bench.verdict(judged) == "withheld"


def test_counted_runs_read_the_ledger_for_the_answers_counting_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[tuple[Any, ...]] = []

    def rows(*args: Any) -> list[dict[str, Any]]:
        read.append(args)
        return [{"run_id": "assistant-1"}, {"run_id": "assistant-3"}]

    monkeypatch.setattr(bench, "ch_rows", rows)
    ledger = bench.Ledger("https://ch.example.com:8443", "reader", "secret", "loom")
    runs = ["assistant-1", "assistant-2", "assistant-3"]
    assert bench.counted_runs(ledger, "acme", "ns", runs) == {"assistant-1", "assistant-3"}
    ((url, user, password, sql, params),) = read
    assert (url, user, password) == (ledger.url, ledger.user, ledger.password)
    assert params == {
        "org": "acme",
        "namespace": "ns",
        "runs": "['assistant-1','assistant-2','assistant-3']",
        "ops": "['insights.query','knowledge.query']",
    }
    assert "FROM loom.agent_events" in sql and "error_code = ''" in sql


def test_an_unanswerable_line_passes_on_an_abstention_with_no_support() -> None:
    line = UNANSWERABLE[0]
    said = "Searched: all sources. The indexed sources do not answer this."
    assert bench.judge_abstention(line, _asked(said, "none")).passed
    # A claim, and an abstention its citations still mark otherwise, both fail.
    assert not bench.judge_abstention(line, _asked("It launched in 2019.", "unsupported")).passed
    assert not bench.judge_abstention(line, _asked(said, "supported")).passed
    (judged,) = bench.judge_asked([(line, _asked(said, "none"), "")], bench.judge_abstention)
    assert judged.passed and judged.run_id == "assistant-1"


def test_an_unanswerable_line_needs_the_corpus_abstention() -> None:
    """The sentence for memory says nothing of what was searched, so it fails the line,
    though the line records the answer abstained; the corpus line passes in any case and
    emphasis."""
    line = UNANSWERABLE[0]
    memory = bench.judge_abstention(line, _asked("Nothing stored in Loom answers this.", "none"))
    assert not memory.passed and memory.abstained
    said = "Searched: tickets. **the indexed  sources do not answer THIS**"
    assert bench.judge_abstention(line, _asked(said, "none")).passed


def test_a_statement_in_the_instructions_or_the_guide_withholds_a_count_run() -> None:
    assert bench.holds_sql("SELECT count() FROM docs_late WHERE x")
    assert bench.holds_sql("select a, b\nfrom tickets")
    assert bench.holds_sql("SELECT * FROM tickets")
    # One plain column: the table ends the text or comes before the next clause.
    assert bench.holds_sql("select title from docs")
    assert bench.holds_sql("select title from docs order by title")
    # A sentence that names the keyword, or reads "select ... from", is no statement.
    assert not bench.holds_sql("Run a SELECT with the SQL tool; cite the statement it returns.")
    assert not bench.holds_sql("Select the newest tickets from the board")
    assert not bench.holds_sql("Select one from the list.")

    def guide(content: str) -> bench.Post:
        def post(path: str, body: dict[str, Any]) -> Any:
            assert path == "/v1/namespace.guide_get" and body["namespace"] == "ns"
            return {"found": bool(content), "content": content}

        return post

    assert bench.prompt_sql(guide(""), "acme", "ns") == ""
    assert bench.prompt_sql(guide("Count with `SELECT count() FROM docs`."), "acme", "ns") == (
        "the namespace's guide holds a SQL statement"
    )


# ---- false abstentions

ABSTAINS = "Searched: all sources. The indexed sources do not answer this."


def _abstaining() -> dict[str, list[bench.Judged | bench.TimeJudged | bench.AskJudged]]:
    """By set the sources answer, a line whose answer passes it and abstains anyway, then
    one whose answer passes it without abstaining."""
    line = LINES[0]
    cited = _answer((line.target_uri, True))
    last_week = next(t for t in TIMED if t.since == "week-1w" and t.sources)
    window = {"since": "2026-12-07T00:00:00Z", "until": "2026-12-14T00:00:00Z", "date": "created"}
    searched = {"searched": _searched({"query": "q", "sources": ["wiki"], **window})}
    whole = next(c for c in COUNTS if not c.cut_set)
    return {
        "identifiers": [
            bench.judge(line, {**cited, "answer": f"{line.owner} owns it. {ABSTAINS}"}),
            bench.judge(line, {**cited, "answer": f"{line.owner} owns it."}),
        ],
        "time_scoped": [
            bench.judge_time(last_week, {**searched, "answer": ABSTAINS}, ASKED),
            bench.judge_time(last_week, {**searched, "answer": "Two pages changed."}, ASKED),
        ],
        "aggregates": [
            bench.judge_count(whole, _cited(f"12 documents. {ABSTAINS}"), True),
            bench.judge_count(whole, _cited("12 documents."), True),
        ],
    }


def test_each_answered_set_records_an_answer_that_abstains() -> None:
    abstaining = _abstaining()
    assert list(abstaining) == list(bench.ANSWERABLE)
    assert "unanswerable" not in bench.ANSWERABLE
    for name, (abstained, answered) in abstaining.items():
        assert (abstained.passed, abstained.abstained) == (True, True), name
        assert (answered.passed, answered.abstained) == (True, False), name


def test_a_set_the_sources_answer_fails_when_too_many_answers_abstain() -> None:
    bound = bench.MAX_FALSE_ABSTENTION
    for name, (abstained, answered) in _abstaining().items():
        # One answer in ten abstaining is within the bound, two are not.
        tenth = [abstained, *[replace(answered, id=f"l{n}") for n in range(9)]]
        assert bench.verdict(tenth, max_false_abstention=bound) == "pass", name
        fifth = [abstained, abstained, *tenth[2:]]
        assert bench.verdict(fifth, max_false_abstention=bound) == "fail", name
        # Without a bound, as on `unanswerable`, every line passing passes.
        assert bench.verdict(fifth) == "pass", name

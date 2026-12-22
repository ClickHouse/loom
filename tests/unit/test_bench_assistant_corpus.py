"""The identifier bench's set, documents and judge, offline: no server is called."""

from __future__ import annotations

import re
from typing import Any

from bench import assistant_corpus as bench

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

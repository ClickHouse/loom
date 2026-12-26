"""The fault gate's oracle on the content profile's synthetic ledgers: a document acknowledged
at its head insert and missing after quiesce fails I1, an erased version a search returns
fails I2, a head a restore replayed over a later revision fails I1, a revision served
outside its readers or replayed over a narrowing fails I2, another org's sentinel in a search
page fails I3, and clean ledgers pass. The replayed-head check judges only reads a content
shard served."""

from __future__ import annotations

from typing import Any

from scripts.gates.testsupport.fault_gate.oracle import (
    Erasure,
    Hit,
    Read,
    ReadBack,
    Report,
    Snapshot,
    Write,
    judge,
)

A = "fg-a"
NS = "ns-1"
URI = "https://docs.example.com/fg-a/ns-1/k-1"


def _doc(n: int, at: float, **kw: Any) -> Write:
    base: dict[str, Any] = {"org": A, "namespace": NS, "key": URI, "sentinel": f"fg:{A}:{n}"}
    base |= {"sent": at, "answered": at + 0.1, **kw}
    return Write(n, "knowledge.upsert", **base)


def _search(
    n: int, at: float, *sentinels: str, audience: str = "", org: str = A, content: bool = True
) -> Read:
    hit = Hit(org, NS, URI, 0, sentinels)
    return Read(
        n, "knowledge.search", org, at, at + 0.2, hits=(hit,), audience=audience, content=content
    )


def _judge(
    writes: list[Write],
    reads: list[Read],
    *,
    erasures: list[Erasure] | None = None,
) -> Report:
    newest = max(writes, key=lambda w: w.sent)
    docs = {(A, NS, URI): ReadBack(True, sentinels=(newest.sentinel,))}
    return judge(writes, reads, erasures or [], {}, docs, Snapshot(), set())


def _violations(report: Report) -> list[str]:
    return [str(v) for v in report.violations]


def test_a_clean_content_ledger_passes() -> None:
    writes = [_doc(1, 10.0, readers=("group:all",)), _doc(2, 20.0, readers=("group:all",))]
    reads = [
        _search(3, 15.0, "fg:fg-a:1"),
        _search(4, 30.0, "fg:fg-a:2", audience="group:all"),
        # Sent before the second revision answered: either revision may serve.
        _search(5, 20.05, "fg:fg-a:1"),
    ]
    assert _violations(_judge(writes, reads)) == []


def test_a_document_acknowledged_at_its_head_insert_and_missing_after_quiesce_fails() -> None:
    w = _doc(1, 10.0)
    docs = {(A, NS, URI): ReadBack(False)}
    report = judge([w], [], [], {}, docs, Snapshot(), set())
    assert _violations(report) == [
        f"I1 request 1 (knowledge.upsert {A}/{NS}/{URI}): acknowledged document revision not"
        " read back"
    ]


def test_an_erased_version_a_search_returns_fails() -> None:
    w = _doc(1, 10.0)
    erasure = Erasure(9, "namespace", A, NS, t_send=20.0, t_done=25.0, state="completed")
    report = _judge([w], [_search(3, 30.0, "fg:fg-a:1")], erasures=[erasure])
    assert "I2 request 3 (knowledge.search fg-a): served fg:fg-a:1 after erasure 9 completed" in (
        _violations(report)
    )


def test_a_replayed_head_a_content_shard_served_over_a_later_revision_fails() -> None:
    writes = [_doc(1, 10.0), _doc(2, 20.0)]
    reads = [_search(3, 30.0, "fg:fg-a:1")]
    assert _violations(_judge(writes, reads)) == [
        f"I1 request 3 (knowledge.search fg-a): served fg:fg-a:1 of {URI} after fg:fg-a:2"
    ]
    # A read no content shard served is not judged.
    elsewhere = [_search(3, 30.0, "fg:fg-a:1", content=False)]
    assert _violations(_judge(writes, elsewhere)) == []


def test_a_revision_open_when_the_newest_was_sent_may_serve() -> None:
    writes = [_doc(1, 10.0, answered=25.0), _doc(2, 20.0)]
    assert _violations(_judge(writes, [_search(3, 30.0, "fg:fg-a:1")])) == []
    # Still open when the read began, too: it may have landed last.
    writes = [_doc(1, 10.0), _doc(2, 20.0), _doc(3, 15.0, answered=30.0)]
    assert _violations(_judge(writes, [_search(4, 26.0, "fg:fg-a:3")])) == []


def test_a_revision_served_outside_its_readers_fails() -> None:
    narrowed = [_doc(1, 10.0, readers=("group:all",)), _doc(2, 20.0, readers=("group:legal",))]
    reads = [
        _search(3, 30.0, "fg:fg-a:2", audience="group:all"),
        _search(4, 31.0, "fg:fg-a:2", audience="group:legal"),
    ]
    assert _violations(_judge(narrowed, reads)) == [
        f"I2 request 3 (knowledge.search fg-a): served fg:fg-a:2 of {URI} to group:all, outside"
        " its readers"
    ]
    # A widening sent while the read ran does not let it serve the narrow revision's text.
    widened = [
        _doc(1, 10.0, readers=("group:legal",)),
        _doc(2, 29.9, answered=40.0, readers=("group:all",)),
    ]
    assert _violations(_judge(widened, [_search(3, 30.0, "fg:fg-a:1", audience="group:all")])) == [
        f"I2 request 3 (knowledge.search fg-a): served fg:fg-a:1 of {URI} to group:all, outside"
        " its readers"
    ]
    # Nor does an answer before any revision was acknowledged.
    unanswered = [_doc(1, 29.9, answered=40.0, readers=("group:legal",))]
    read = _search(3, 30.0, "fg:fg-a:1", audience="group:all")
    assert _violations(_judge(unanswered, [read])) == [
        f"I2 request 3 (knowledge.search fg-a): served fg:fg-a:1 of {URI} to group:all, outside"
        " its readers"
    ]


def test_a_head_replayed_over_a_narrowing_fails() -> None:
    writes = [_doc(1, 10.0, readers=("group:all",)), _doc(2, 20.0, readers=("group:legal",))]
    reads = [_search(3, 30.0, "fg:fg-a:1", audience="group:all")]
    assert _violations(_judge(writes, reads)) == [
        f"I1 request 3 (knowledge.search fg-a): served fg:fg-a:1 of {URI} after fg:fg-a:2",
        f"I2 request 3 (knowledge.search fg-a): served {URI} to group:all after fg:fg-a:2"
        " narrowed it",
    ]


def test_a_write_sent_since_the_narrowing_may_have_widened_it() -> None:
    writes = [
        _doc(1, 10.0, readers=("group:legal",)),
        _doc(2, 29.9, answered=40.0, readers=("group:all",)),
    ]
    reads = [_search(3, 30.0, "fg:fg-a:2", audience="group:all")]
    assert _violations(_judge(writes, reads)) == []


def test_a_search_reporting_its_shortfall_is_not_judged_for_replay() -> None:
    writes = [_doc(1, 10.0), _doc(2, 20.0)]
    read = _search(3, 30.0, "fg:fg-a:1")
    read.short = True
    assert _violations(_judge(writes, [read])) == []


def test_another_orgs_sentinel_in_a_search_page_fails() -> None:
    writes = [_doc(1, 10.0)]
    page = Read(
        3, "knowledge.search", "fg-b", 30.0, 30.2, hits=(Hit("fg-b", NS, URI, 0, ("fg:fg-a:1",)),)
    )
    assert _violations(_judge(writes, [page])) == [
        "I3 request 3 (knowledge.search fg-b): returned fg:fg-a:1 of another org"
    ]

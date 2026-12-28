"""`code.bisect_candidates` cut by a reply budget: the candidates it left out are parked
by their PR numbers, each with the place the bisect read it from and as it was served,
and the `page` the cut's `next` names reads each again there under the caller's access
now, with no scan, rerank or model call."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.context import principal_of, set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_history import CodeBisectCandidatesInput, CodeBisectCandidatesOutput
from server.code.app import bisect
from server.code.app import parked_reads as code_reads
from server.core.errors import BackendUnavailableError
from server.memory.app.loom_search import parked
from server.operations.base import Role
from server.settings import settings
from server.tracker.app import binding, handlers
from server.tracker.domain import bisect as bi
from server.transport.reply_budget import PARKERS
from tests.unit._search_pages_fakes import PageStore

ORG, NS = "acme", "acme-code"
PRIMARY, LINKED = "acme-qa", "acme-qa-old"


def _auth(subject: str = "alice") -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(NS,), roles=(Role.VIEWER,), is_service_account=False
    )


@pytest.fixture(autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    set_current_auth(_auth())
    yield
    set_current_auth(None)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> PageStore:
    pages = PageStore()
    monkeypatch.setattr(parked, "get_client", lambda: pages)

    async def no_narrowing(org: str, namespaces: list[str]) -> None:
        return None

    monkeypatch.setattr(parked, "narrow_to", no_narrowing)
    return pages


@pytest.fixture
def no_bisect(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page runs no part of the bisect."""

    async def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("a page runs no scan, rerank or model call")

    monkeypatch.setattr(bisect, "_run_bisect", refused)


def _candidate(number: int, title: str) -> dict[str, Any]:
    return bi.Candidate(
        pr_number=number,
        title=title,
        author="dev",
        merged_at="2026-03-01",
        minor_version="26.3",
        matched_paths=["src/a.cpp"],
        score=1 - number / 1000,
        why=["touches_symbol"],
    ).as_dict()


def _answer() -> CodeBisectCandidatesOutput:
    """A bisect's answer of four candidates: two its bound tracker's scan found, one a
    linked tracker's and one the repository's own PR ledger's."""
    out = CodeBisectCandidatesOutput(
        verdict=bi.CANDIDATES,
        candidates=[
            _candidate(101, "first"),
            _candidate(102, "second"),
            _candidate(103, "third"),
            _candidate(104, "fourth"),
        ],
        tracker_namespace=PRIMARY,
    )
    out._read_in = {101: PRIMARY, 102: PRIMARY, 103: LINKED, 104: ""}
    return out


def _input(**over: Any) -> CodeBisectCandidatesInput:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "symbols": ["DB::MergeTree::read"],
        "text": "the merge reads a stale part",
        "reply_chars": 900,
    }
    return CodeBisectCandidatesInput(**{**body, **over})


async def _cut(out: CodeBisectCandidatesOutput, input: CodeBisectCandidatesInput, kept: int):
    """What the transport does with a cut that keeps the first `kept` candidates."""
    park = PARKERS["code.bisect_candidates"](out, _auth(), input)
    return await park(out.candidates[kept:], kept)


def _reachable(monkeypatch: pytest.MonkeyPatch, trackers: list[str]) -> None:
    async def authorized(org: str, code_ns: str, **_: Any) -> list[str]:
        assert (org, code_ns) == (ORG, NS)
        return list(trackers)

    monkeypatch.setattr(binding, "authorized_tracker_namespaces", authorized)


def _held(monkeypatch: pytest.MonkeyPatch, prs: dict[str, dict[int, str]]) -> list[Any]:
    """Each place's PRs by number and title now, "" the ledger; returns the reads made."""
    reads: list[Any] = []

    async def records(input: Any) -> list[dict[str, Any]]:
        reads.append((input.namespace, list(input.numbers)))
        held = prs.get(input.namespace, {})
        return [
            {"number": n, "kind": "pr", "state": "merged", "title": held[n], "url": ""}
            for n in input.numbers
            if n in held
        ]

    class _Ledger:
        async def prs_by_number(self, org: str, ns: str, numbers: list[int]) -> Any:
            reads.append(("", list(numbers)))
            held = prs.get("", {})
            return {n: {"pr_number": n, "title": held[n]} for n in numbers if n in held}

    monkeypatch.setattr(handlers, "tracker_records", records)
    monkeypatch.setattr(code_reads, "CodeRepo", _Ledger)
    return reads


@pytest.mark.asyncio
async def test_a_cut_parks_each_left_out_candidate_by_its_number_and_place(
    store: PageStore,
) -> None:
    out = _answer()
    call = await _cut(out, _input(), 1)
    assert call is not None and call.op == "code.bisect_candidates"
    # The page carries no symbol, path or text: a build that takes no `page` refuses it
    # and runs nothing.
    assert call.arguments == {
        "page": call.arguments["page"],
        "org": ORG,
        "namespace": NS,
        "reply_chars": 900,
    }
    blob = json.loads(store.inserts[0][1][0]["content"])
    assert (blob["v"], blob["op"], blob["kept"]) == (3, "code.bisect_candidates", 1)
    assert blob["principal"] == principal_of(_auth())
    assert [(r["section"], r["item"], r["tracker"]) for r in blob["refs"]] == [
        ("code", "102", PRIMARY),
        ("code", "103", LINKED),
        ("code", "104", ""),
    ]
    assert all(r["kind"] == "pr" and "causes_in" not in r for r in blob["refs"])
    assert [r["reading"] for r in blob["refs"]] == out.candidates[1:]


@pytest.mark.asyncio
async def test_a_page_reads_each_candidate_again_where_the_bisect_read_it(
    monkeypatch: pytest.MonkeyPatch, store: PageStore, no_bisect: None
) -> None:
    """Each candidate is served as the bisect ranked and marked it, with its title as read
    now; one whose tracker the caller no longer reaches, or whose PR is gone, is left out
    under `changed_since_page`."""
    out = _answer()
    call = await _cut(out, _input(), 0)
    _reachable(monkeypatch, [PRIMARY])  # the linked tracker is out of reach now
    reads = _held(monkeypatch, {PRIMARY: {101: "first, renamed"}, "": {104: "fourth"}})
    page = await bisect.handle_code_bisect_candidates(CodeBisectCandidatesInput(**call.arguments))
    assert [c["pr_number"] for c in page.candidates] == [101, 104]
    assert page.candidates[0] == {**out.candidates[0], "title": "first, renamed"}
    assert page.candidates[1] == out.candidates[3]
    assert page.verdict == bi.CANDIDATES and page.causes == ["changed_since_page"]
    assert page.candidates_from == "tracker"
    assert sorted(reads) == [("", [104]), (PRIMARY, [101, 102])]


@pytest.mark.asyncio
async def test_a_page_cut_again_continues_in_its_own_list(
    monkeypatch: pytest.MonkeyPatch, store: PageStore, no_bisect: None
) -> None:
    call = await _cut(_answer(), _input(), 0)
    _reachable(monkeypatch, [PRIMARY, LINKED])
    _held(monkeypatch, {PRIMARY: {101: "a", 102: "b"}, LINKED: {103: "c"}, "": {104: "d"}})
    paged = CodeBisectCandidatesInput(**call.arguments)
    page = await bisect.handle_code_bisect_candidates(paged)
    assert [c["pr_number"] for c in page.candidates] == [101, 102, 103, 104]
    again = await _cut(page, paged, 2)
    assert again is not None and len(store.inserts) == 1, "a page parks nothing of its own"
    assert again.arguments["page"] == call.arguments["page"].replace("@0", "@2")
    rest = await bisect.handle_code_bisect_candidates(CodeBisectCandidatesInput(**again.arguments))
    assert [c["pr_number"] for c in rest.candidates] == [103, 104]
    assert rest.causes == []


@pytest.mark.asyncio
async def test_a_page_of_another_caller_or_none_answers_page_expired(
    store: PageStore, no_bisect: None
) -> None:
    call = await _cut(_answer(), _input(), 1)
    set_current_auth(_auth("mallory"))
    for handle in (call.arguments["page"], "page/0123456789abcdef0123@0"):
        page = await bisect.handle_code_bisect_candidates(_input(page=handle))
        assert (page.verdict, page.causes, page.candidates) == (bi.UNKNOWN, ["page_expired"], [])


@pytest.mark.asyncio
async def test_a_tracker_that_cannot_answer_leaves_the_page_unknown(
    monkeypatch: pytest.MonkeyPatch, store: PageStore, no_bisect: None
) -> None:
    from server.observability import degradations

    call = await _cut(_answer(), _input(), 1)
    _reachable(monkeypatch, [PRIMARY, LINKED])

    async def down(input: Any) -> list[dict[str, Any]]:
        raise BackendUnavailableError("the tracker record is unavailable")

    monkeypatch.setattr(handlers, "tracker_records", down)
    with degradations.scoped():
        page = await bisect.handle_code_bisect_candidates(
            CodeBisectCandidatesInput(**call.arguments)
        )
    assert (page.verdict, page.candidates) == (bi.UNKNOWN, [])
    assert page.causes == ["tracker_unavailable"] and page.tracker_unavailable is True


@pytest.mark.asyncio
async def test_a_page_whose_candidates_all_changed_answers_unknown(
    monkeypatch: pytest.MonkeyPatch, store: PageStore, no_bisect: None
) -> None:
    """A page that serves none of its candidates does not say the window holds none: what
    it left out is not known to be clear of the bug."""
    call = await _cut(_answer(), _input(), 1)
    _reachable(monkeypatch, [])
    _held(monkeypatch, {})  # the ledger's PR is gone too
    page = await bisect.handle_code_bisect_candidates(CodeBisectCandidatesInput(**call.arguments))
    assert (page.verdict, page.candidates) == (bi.UNKNOWN, [])
    assert page.causes == ["changed_since_page"] and page.candidates_from == "none"


def _named(answer: CodeBisectCandidatesOutput) -> CodeBisectCandidatesOutput:
    """`answer` with its ledger candidate named as the cause by a later PR of the bound
    tracker, whose title the bisect read there, and by the fix the caller named."""
    causes = [{"pr_number": 120, "title": "Revert the stale part read"}]
    answer.candidates[3]["named_cause_by"] = [*causes, {"pr_number": 130, "role": "fix"}]
    return answer


@pytest.mark.asyncio
async def test_a_candidate_names_its_causes_only_while_their_tracker_is_reached(
    monkeypatch: pytest.MonkeyPatch, store: PageStore, no_bisect: None
) -> None:
    """The later PRs that name a candidate as the cause, with their titles, were read in
    the tracker bound to the code namespace: a page serves them only to a caller who still
    reaches it, even for a candidate read from the repository's own ledger."""
    out = _named(_answer())
    call = await _cut(out, _input(), 3)
    blob = json.loads(store.inserts[0][1][0]["content"])
    assert [r.get("causes_in") for r in blob["refs"]] == [PRIMARY]
    _held(monkeypatch, {"": {104: "fourth"}})
    _reachable(monkeypatch, [PRIMARY])
    page = await bisect.handle_code_bisect_candidates(CodeBisectCandidatesInput(**call.arguments))
    assert page.candidates == [out.candidates[3]]
    _reachable(monkeypatch, [])
    page = await bisect.handle_code_bisect_candidates(CodeBisectCandidatesInput(**call.arguments))
    unnamed = {k: v for k, v in out.candidates[3].items() if k != "named_cause_by"}
    assert page.candidates == [unnamed] and page.causes == []


def test_each_candidate_is_read_where_its_scan_found_it() -> None:
    ranked = [bi.Candidate(n, "t", "a", "", "") for n in (1, 2, 3)]
    linked = [{"pr_number": 1}, {"pr_number": 2, "tracker_namespace": LINKED}]
    assert bisect._read_in(ranked, linked, "tracker", PRIMARY) == {
        1: PRIMARY,
        2: LINKED,
        3: PRIMARY,  # named by the graph or added by the fusion
    }
    ledger = [{"pr_number": 1}, {"pr_number": 2}]
    assert bisect._read_in(ranked, ledger, "code_history", PRIMARY) == {1: "", 2: "", 3: PRIMARY}

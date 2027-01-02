"""The namespaces a `repo` list and inspect's repository totals read
(`marks_read.repo_namespaces`, `event_namespaces`): candidates read a page at a time, the
ones the caller cannot read dropped before the cap of 200, a cut list noted under the op
reading it, one whose check could not be verified left out and noted, and the gate's own
rules when auth is off. Each also drops, before the cap, a candidate holding no mark, or
for inspect's trend no mark event, its label scope serves, judged in slices of the cap
plus one, until past the cap. A derived shadow's name stands for its target, gated by the
target's name, and a namespace takes its place at the first of its names that holds a
served mark or event. No statement runs."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from server.auth import authz
from server.auth.authz import CachedGate
from server.knowledge.app import marks_read
from server.knowledge.store import document_marks
from server.observability import degradations
from server.operations.base import Role

CAP = marks_read.REPO_NAMESPACES_MAX


class _Gate(CachedGate):
    """A token's gate that admits the namespaces in `readable` at viewer and could not
    verify its check of those in `unsure`; `admits`, and what it marks or notes, are the
    real gate's."""

    readable: frozenset[str] = frozenset()
    unsure: frozenset[str] = frozenset()

    def __init__(self, auth: Any, org: str, **kw: Any) -> None:
        assert org == "acme"
        super().__init__(auth, org, **kw)

    async def verdict(self, namespace: str, role: Role, **_: Any) -> bool | None:
        assert role is Role.VIEWER
        if namespace in self.unsure:
            return None
        return namespace in self.readable


class _Pages:
    """The candidate namespaces a store read pages through, as a test sets them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.namespaces: list[str] = []
        self.afters: list[str] = []
        monkeypatch.setattr(document_marks, "repo_namespaces_page", self._open)
        monkeypatch.setattr(document_marks, "event_namespaces_page", self._events)
        monkeypatch.setattr(document_marks, "NAMESPACES_PAGE", 100)
        monkeypatch.setattr(marks_read, "current_auth", lambda: object())
        monkeypatch.setattr(marks_read, "CachedGate", _Gate)

    def _page(self, after: str) -> list[str]:
        self.afters.append(after)
        later = [ns for ns in self.namespaces if ns > after]
        return later[: document_marks.NAMESPACES_PAGE]

    async def _open(self, org: str, repo_id: str, *, after: str) -> list[str]:
        assert (org, repo_id) == ("acme", "r1")
        return self._page(after)

    async def _events(
        self, org: str, repo_id: str, *, first: date, last: date, after: str
    ) -> list[str]:
        assert (org, repo_id, first, last) == ("acme", "r1", date(2026, 3, 1), date(2026, 3, 30))
        return self._page(after)


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> _Pages:
    return _Pages(monkeypatch)


class _Served:
    """The judgement of the candidates by their served marks
    (`document_marks.served_mark_namespaces`) and by their served events
    (`served_event_namespaces`), keeping those not in `hidden`; the candidates of each
    call are kept, the events' in `event_calls`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hidden: frozenset[str] = frozenset()
        self.calls: list[list[str]] = []
        self.event_calls: list[list[str]] = []
        monkeypatch.setattr(document_marks, "served_mark_namespaces", self._judge)
        monkeypatch.setattr(document_marks, "served_event_namespaces", self._judge_events)

    async def _judge(self, org: str, namespaces: list[str], repo_id: str) -> list[str]:
        assert (org, repo_id) == ("acme", "r1")
        self.calls.append(list(namespaces))
        return [ns for ns in namespaces if ns not in self.hidden]

    async def _judge_events(
        self, org: str, namespaces: list[str], repo_id: str, *, first: date, last: date
    ) -> list[str]:
        assert (org, repo_id, first, last) == ("acme", "r1", date(2026, 3, 1), date(2026, 3, 30))
        self.event_calls.append(list(namespaces))
        return [ns for ns in namespaces if ns not in self.hidden]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> _Served:
    return _Served(monkeypatch)


def _names(count: int, prefix: str = "ns") -> list[str]:
    return [f"{prefix}{n:04}" for n in range(count)]


async def _repo(op: str = "knowledge.list") -> list[str]:
    return await marks_read.repo_namespaces("acme", "r1", op=op)


async def _events(op: str = "knowledge.inspect") -> list[str]:
    first, last = date(2026, 3, 1), date(2026, 3, 30)
    return await marks_read.event_namespaces("acme", "r1", first=first, last=last, op=op)


@pytest.mark.parametrize("read", [_repo, _events])
async def test_unreadable_namespaces_are_dropped_before_the_cap(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    """Fails when namespaces the caller cannot read count toward the cap and crowd out
    readable ones on a later page, or a page is read past the last."""
    secret, open_ = _names(300, "a-secret"), _names(CAP, "b-open")
    pages.namespaces = [*secret, *open_]
    monkeypatch.setattr(_Gate, "readable", frozenset(open_))
    with degradations.scoped():
        assert await read() == open_
        assert degradations.current() == []
    assert pages.afters == ["", secret[99], secret[199], secret[299], open_[99], open_[199]]


@pytest.mark.parametrize(
    ("read", "op"),
    [(_repo, "knowledge.list"), (_repo, "knowledge.inspect"), (_events, "knowledge.inspect")],
)
@pytest.mark.parametrize(("readable", "capped"), [(CAP, False), (CAP + 1, True)])
async def test_a_cut_list_is_noted_under_the_op_reading_it(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch, read: Any, op: str, readable: int, capped: bool
) -> None:
    """Fails when exactly 200 readable namespaces are noted as cut, 201 are not cut to 200
    with a note, or the note names another op than the one reading them."""
    pages.namespaces = _names(readable)
    monkeypatch.setattr(_Gate, "readable", frozenset(pages.namespaces))
    with degradations.scoped():
        assert await read(op) == pages.namespaces[:CAP]
        noted = degradations.current()
    assert noted == ([f"{op}: repo_namespaces_capped (r1)"] if capped else [])


async def test_auth_off_asks_the_gate_for_each_namespace(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, with auth off, a namespace is kept without the gate's own rules
    (`row_reach`) admitting it at viewer, or a refusal it could not verify keeps one or
    goes unnoted."""
    asked: list[tuple[str, str, Role]] = []
    answers = {"docs": True, "secret": False, "team": True, "unverified": None}

    async def reach(org: str, namespace: str, role: Role) -> bool | None:
        asked.append((org, namespace, role))
        return answers[namespace]

    monkeypatch.setattr(marks_read, "current_auth", lambda: None)
    monkeypatch.setattr(authz, "row_reach", reach)  # as `readable_among` asks it
    pages.namespaces = sorted(answers)
    with degradations.scoped():
        assert await _repo() == ["docs", "team"]
        assert degradations.current() == ["identity: mark_namespaces_unverified"]
    assert asked == [("acme", ns, Role.VIEWER) for ns in pages.namespaces]


@pytest.mark.parametrize("read", [_repo, _events])
async def test_a_namespace_whose_check_could_not_be_verified_is_left_out_and_noted(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    """Fails when a namespace Loom found, whose check could not be verified, is kept or
    leaves no note: the answer is whole without it, so it is noted in `degraded`, naming
    no namespace, and the request is not marked the server's."""
    from server.auth import fail_closed
    from server.core import request_work

    pages.namespaces = ["a-open", "b-unverified", "c-secret"]
    monkeypatch.setattr(_Gate, "readable", frozenset({"a-open"}))
    monkeypatch.setattr(_Gate, "unsure", frozenset({"b-unverified"}))
    request_work.begin()
    with degradations.scoped():
        assert await read() == ["a-open"]
        assert degradations.current() == ["identity: mark_namespaces_unverified"]
    assert not fail_closed.answered_unverified()


async def test_a_repo_list_reads_on_past_a_page_of_candidates_it_serves_nothing_of(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page whose readable candidates all hold only marks the caller is not
    served ends the list, or those candidates count toward the cap."""
    hidden, open_ = _names(100, "a-hidden"), _names(50, "b-open")
    pages.namespaces = [*hidden, *open_]
    served.hidden = frozenset(hidden)
    monkeypatch.setattr(_Gate, "readable", frozenset(pages.namespaces))
    with degradations.scoped():
        assert await _repo() == open_
        assert degradations.current() == []
    assert pages.afters == ["", hidden[99]]
    assert served.calls == [hidden, open_]


async def test_a_repo_list_judges_slices_of_the_cap_plus_one_until_past_the_cap(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One judgement binds at most the cap plus one candidates, the one that shows the cap
    is passed, and the list stops judging once it is: fails when a page of 1,000 is
    judged whole, a slice is longer or shorter than that while candidates remain, or a
    slice is judged past the cap."""
    monkeypatch.setattr(document_marks, "NAMESPACES_PAGE", 1_000)
    names = _names(450)
    pages.namespaces = names
    served.hidden = frozenset(names[:150])
    monkeypatch.setattr(_Gate, "readable", frozenset(names))
    with degradations.scoped():
        assert await _repo() == names[150 : 150 + CAP]
        assert degradations.current() == ["knowledge.list: repo_namespaces_capped (r1)"]
    assert served.calls == [names[: CAP + 1], names[CAP + 1 : 2 * (CAP + 1)]]
    assert pages.afters == [""]


async def test_a_repo_list_near_the_cap_judges_hidden_candidates_a_slice_at_a_time(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the cap's worth of served candidates sorted before 300 hidden ones, the hidden
    ones are judged in slices of the cap plus one, as the first ones were: fails when a
    slice shrinks to the room left under the cap, which would send one judgement per
    hidden candidate."""
    monkeypatch.setattr(document_marks, "NAMESPACES_PAGE", 1_000)
    names = _names(CAP + 300)
    pages.namespaces = names
    served.hidden = frozenset(names[CAP:])
    monkeypatch.setattr(_Gate, "readable", frozenset(names))
    with degradations.scoped():
        assert await _repo() == names[:CAP]
        assert degradations.current() == []
    assert [len(call) for call in served.calls] == [CAP + 1, CAP + 1, 98]
    assert pages.afters == [""]


async def test_a_repo_list_judges_a_shadows_name_for_its_target(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A labelled document's marks are stored under its target's derived shadow, whose
    name the gate refuses: fails when a namespace the caller reads whose only marks in
    the repository sit in its shadow is dropped by that refusal, or when the shadow of a
    namespace the caller does not read is judged."""
    pages.namespaces = ["a-open", "secret~derived", "team~derived"]
    monkeypatch.setattr(_Gate, "readable", frozenset({"a-open", "team"}))
    with degradations.scoped():
        assert await _repo() == ["a-open", "team"]
        assert degradations.current() == []
    assert served.calls == [["a-open", "team~derived"]]


async def test_a_namespace_listed_by_its_own_name_is_not_judged_again_for_its_shadow(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace kept for a mark under its own name is listed twice, or its
    shadow's name on a later page is judged again."""
    pages.namespaces = [*_names(99), "team", "team~derived"]
    monkeypatch.setattr(_Gate, "readable", frozenset({*_names(99), "team"}))
    assert await _repo() == [*_names(99), "team"]
    assert served.calls == [[*_names(99), "team"]]
    assert pages.afters == ["", "team"]


async def test_a_namespace_hidden_at_a_pages_end_is_listed_for_its_shadow_on_the_next(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`team`'s own name ends the first page and holds no mark the caller is served, and
    its shadow's name starts the next with one it is: fails when the judgement of its own
    name on one page keeps its shadow's name on the next from listing it."""
    pages.namespaces = [*_names(99), "team", "team~derived"]
    served.hidden = frozenset({"team"})
    monkeypatch.setattr(_Gate, "readable", frozenset({*_names(99), "team"}))
    assert await _repo() == [*_names(99), "team"]
    assert served.calls == [[*_names(99), "team"], ["team~derived"]]
    assert pages.afters == ["", "team"]


async def test_a_namespace_listed_in_one_slice_is_not_judged_again_in_the_next(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a shadow's name, in the slice after the one that listed its target by
    its own name, is judged again."""
    monkeypatch.setattr(document_marks, "NAMESPACES_PAGE", 1_000)
    names = _names(CAP)
    pages.namespaces = [*names, "team", "team~derived"]
    served.hidden = frozenset(names[:100])
    monkeypatch.setattr(_Gate, "readable", frozenset({*names, "team"}))
    assert await _repo() == [*names[100:], "team"]
    assert served.calls == [[*names, "team"]]


@pytest.mark.parametrize(
    ("read", "op"),
    [(_repo, "knowledge.list"), (_repo, "knowledge.inspect"), (_events, "knowledge.inspect")],
)
@pytest.mark.parametrize(
    "names",
    [["team", "team-a", "team~derived"], ["team-a", "team~derived"]],
    ids=["a hidden mark under its own name", "no mark under its own name"],
)
async def test_a_namespace_served_only_in_its_shadow_takes_the_shadows_place(
    names: list[str],
    read: Any,
    op: str,
    pages: _Pages,
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace counts toward the cap at the first of its names that holds a mark, or a
    mark event, the caller is served, so one under its own name that the caller is not
    served moves it nowhere: with a cap of one, `team` is cut after `team-a` whether or
    not its own name holds a hidden one. Fails when a hidden mark places it first, so the
    cut tells the two worlds apart."""
    monkeypatch.setattr(marks_read, "REPO_NAMESPACES_MAX", 1)
    pages.namespaces = names
    served.hidden = frozenset({"team"})
    monkeypatch.setattr(_Gate, "readable", frozenset({"team", "team-a"}))
    with degradations.scoped():
        assert await read(op) == ["team-a"]
        assert degradations.current() == [f"{op}: repo_namespaces_capped (r1)"]


async def test_inspects_namespaces_are_judged_by_the_marks_and_events_the_scope_serves(
    pages: _Pages, served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspect's repository totals and flag precision read the namespaces the caller reads
    that hold a mark, or saw a mark event, its label scope serves: fails when either list
    keeps a namespace whose marks or events are all of hidden documents, or judges its
    candidates by the other list's rows."""
    pages.namespaces = _names(3)
    served.hidden = frozenset(pages.namespaces[:1])
    monkeypatch.setattr(_Gate, "readable", frozenset(pages.namespaces))
    shared = marks_read.MarkNamespaces("acme", op="knowledge.inspect")
    holding, active = await shared.of("r1", first=date(2026, 3, 1), last=date(2026, 3, 30))
    assert holding == active == pages.namespaces[1:]
    assert served.calls == served.event_calls == [pages.namespaces]


@pytest.mark.parametrize(
    ("read", "op"),
    [(_repo, "knowledge.list"), (_repo, "knowledge.inspect"), (_events, "knowledge.inspect")],
    ids=["repo list", "inspect", "events"],
)
async def test_every_read_of_the_candidates_holds_the_figures_back(
    pages: _Pages, served: _Served, read: Any, op: str
) -> None:
    """The candidates' pages read the org's marks of every namespace, those the caller
    does not read included: fails when a read of them, inspect's too, leaves the request's
    store figures in place, whatever the pages find."""
    from server.core import request_work

    request_work.begin()
    assert not request_work.store_parts_withheld()
    assert await read(op) == []
    assert request_work.store_parts_withheld()

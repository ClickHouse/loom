"""What a reader is told of the decisions a document rests on (`decision_mark_reads`): a
decision part's decision and who changed it, and a get's Rests on list, each read in the
reader's scope.

A defect these fail on: a part or an entry naming the key, the scenario or the kind of a
decision its reader cannot read, a failed read served as unreadable or current, an entry
in another state or order than the list declares, the namespace hint missing for a bare
key or offered for a qualified one, or a change credited to a writer the reader may not
know of or to an erased one."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.core import request_work
from server.core.diagnostics import private_work
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import decision_links, decision_mark_reads
from server.knowledge.app.decision_mark_reads import (
    DecisionPage,
    RestsOnEntries,
    RestsOnRead,
    decision_part_out,
    rests_on_entries,
    rests_on_out,
)
from server.knowledge.domain.decision_links import join_address, split_address
from server.knowledge.domain.document_links import UNVERIFIED, LinkWarning
from server.knowledge.domain.mark_notes import UNREADABLE_SCENARIO
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.documents import DocumentRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import KeyState, ReaderView
from server.memory.domain.decision_digest import claims_digest, outcome_digest
from server.memory.store.records import ScopedRow
from server.observability import degradations, invocation
from server.operations.base import Role
from tests.unit._served_marks import decision_change, stored_decision_mark
from tests.unit.test_decision_targets import D2, D3, OWN_A, PAYLOAD, T0, D, Store, history, ver
from tests.unit.test_decision_targets import NS as TEAM
from tests.unit.test_decision_targets import store as store  # the fixture

DOC_NS = "team-arch"
KEPT_AT = datetime(2026, 12, 10, 8, 0)


def addr(c: str, ns: str = "code-shop") -> str:
    return f"{ns}/decision:{c * 16}"


def view(c: str, ns: str = "code-shop", **over: Any) -> tuple[tuple[str, str], ReaderView]:
    """The reader's view of decision `c`: readable, with scenario `Scenario <c>`."""
    fields: dict[str, Any] = {"scenario": f"Scenario {c}", "stage": "decided"}
    return split_address(addr(c, ns)), ReaderView(True, **(fields | over))


def edge(address: str, state: str = "live") -> LinkRow:
    ns, key = split_address(address)
    row: dict[str, Any] = {
        "org": "acme",
        "namespace": DOC_NS,
        "source_uri": "specs/upload.md",
        "kind": "rests_on",
        "edge_id": f"e-{key}",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:dana",
        "declared_by": "frontmatter",
        "target_namespace": ns,
        "target_uri": key,
        "target_key": 1,
        "target_user_id": "-",
        "target_revision": 3,
        "target_sha256": "",
        "state": state,
        "target_revision_now": 4,
        "checked_at": KEPT_AT,
        "tombstoned_at": None,
        "version": 1,
    }
    return row  # type: ignore[return-value]


def left(address: str, departure: Any, successor: str = "") -> tuple[tuple[str, str], KeyState]:
    """The state of a decision that left (`departure`), superseded by key `successor`."""
    ref = split_address(address)
    return ref, KeyState(
        key=ref[1],
        exists=True,
        live=False,
        stage="decided",
        ordinal=2,
        claims="",
        outcome="",
        success=None,
        team_live=False,
        last_user_id="-",
        departure=departure,
        changed_at=KEPT_AT,
        successor_key=split_address(successor)[1] if successor else "",
        lagging=False,
        fingerprint="",
    )


def warn(code: Any, declared: str = "", detail: str = "") -> LinkWarning:
    return LinkWarning(code, "decisions", declared, detail)


def changed(address: str, kind: str, **over: Any) -> PartChange:
    """`address` changed by `kind` on the day the helpers use, with no successor."""
    state = "deleted" if kind in ("retired", "expired") else "revised"
    return decision_change(address, change_kind=kind, state=state, successor="", **over)


def doc_mark(*changes: PartChange) -> Mark:
    return stored_decision_mark(*changes, namespace=DOC_NS)


def test_rests_on_states() -> None:
    """Each declared address in its state with its sentence, in frontmatter order, then
    the warnings that name no address."""
    b2 = addr("2")
    parts = doc_mark(
        decision_change(addr("b"), successor=b2),
        changed(addr("c"), "revised"),
        replace(changed(addr("d"), "outcome_recorded"), worked=True),
        replace(changed(addr("1"), "outcome_recorded"), worked=False),
        changed(addr("6"), "outcome_recorded"),
        changed(addr("e"), "retired"),
        changed(addr("f"), "expired"),
    )
    gone = addr("9", "ops")
    page = DecisionPage(
        dict([*(view(c) for c in "abcd16ef0734852"), view("9", "ops")]),
        dict(
            [
                left(addr("7"), "retired"),
                left(addr("3"), "superseded", successor=b2),
                left(addr("4"), "expired"),
                left(addr("8"), "superseded", successor=b2),
            ]
        ),
    )
    order = [*(addr(c) for c in "abcd16ef0734859"), gone]
    edges = [edge(a) for a in order[:9]] + [edge(a, "deleted") for a in order[9:12]]
    warnings = [
        warn("not_live", addr("8"), "superseded"),
        warn("not_live", addr("5"), "retired"),
        warn("own_namespace_only", addr("9")),
        warn("not_live", gone, "expired"),
        warn("not_a_key", "ADR-12"),
        warn("limit_exceeded", "", "23"),
    ]
    out = rests_on_out(
        RestsOnRead(edges, order, warnings), parts, page, doc_namespace=DOC_NS, hints={}
    )
    kept = "kept by dana (person) on 2026-12-10; its changes do not mark this document"
    assert [(e.state, e.message) for e in out] == [
        ("current", "Current"),
        ("changed", "Changed: superseded by Scenario 2 on 2026-12-14"),
        ("changed", "Changed: revised on 2026-12-14"),
        ("changed", "Changed: outcome recorded: it worked on 2026-12-14"),
        ("changed", "Changed: outcome recorded: it did not work on 2026-12-14"),
        ("changed", "Changed: outcome recorded on 2026-12-14"),
        ("changed", "Changed: withdrawn on 2026-12-14"),
        ("changed", "Changed: expired on 2026-12-14"),
        ("current", "Current"),
        ("kept", f"Withdrawn; {kept}"),
        ("kept", f"Superseded by Scenario 2; {kept}"),
        ("kept", f"Expired; {kept}"),
        ("not_linked", "Not linked: superseded by Scenario 2 before it was named"),
        ("not_linked", "Not linked: withdrawn before it was named"),
        (
            "not_linked",
            "Not linked: a repository or synced document links only decisions in team-arch",
        ),
        ("not_linked", "Not linked: expired before it was named"),
        ("not_linked", "Not linked: ADR-12 is not a decision key"),
        ("not_linked", "Not linked: decisions: names 23 keys; only the first 20 are linked"),
    ]
    assert not any(e.message.endswith("see Possibly stale") for e in out)
    b = out[1]
    assert (b.namespace, b.key, b.declared, b.scenario, b.stage) == (
        "code-shop",
        "decision:" + "b" * 16,
        addr("b"),
        "Scenario b",
        "decided",
    )
    assert (b.changed_kind, b.successor, b.successor_scenario) == ("superseded", b2, "Scenario 2")
    withdrawn, superseded = out[9], out[10]
    assert (withdrawn.changed_kind, withdrawn.kept_by, withdrawn.kept_at) == (
        "retired",
        "human:dana",
        KEPT_AT,
    )
    assert (superseded.changed_kind, superseded.successor, superseded.successor_scenario) == (
        "superseded",
        b2,
        "Scenario 2",
    )
    before = out[12]
    assert (before.reason, before.changed_kind, before.successor) == ("not_live", "superseded", b2)
    assert [e.reason for e in out[13:]] == [
        "not_live",
        "own_namespace_only",
        "not_live",
        "not_a_key",
        "limit_exceeded",
    ]


def test_entries_only_a_warning_names_follow_the_declared_ones() -> None:
    """A parse written while links waited for the upgrade stores a not_linked_yet warning
    per entry and no pair: each is served, in frontmatter order, as written."""
    bare = "decision:" + "6" * 16
    read = RestsOnRead([], [], [warn("not_linked_yet", addr("5")), warn("not_linked_yet", bare)])
    page = DecisionPage(dict([view("5")]))
    out = rests_on_out(read, None, page, doc_namespace=DOC_NS, hints={})
    waiting = "Not linked yet: links start when the server upgrade finishes"
    assert [(e.state, e.message, e.declared) for e in out] == [
        ("not_linked_yet", waiting, addr("5")),
        ("not_linked_yet", waiting, bare),
    ]
    assert (out[0].readable, out[0].scenario) == (True, "Scenario 5")
    assert (out[1].readable, out[1].namespace, out[1].key) == (False, DOC_NS, bare)
    assert read.entries(DOC_NS) == {
        addr("5"): read.warnings[0],
        f"{DOC_NS}/{bare}": read.warnings[1],
    }


def test_a_served_frontmatter_keeps_only_what_it_names() -> None:
    """A record an earlier build parsed with a hidden frontmatter passage in names what
    that passage declared: a linked decision, a key not linked yet, an unknown one, an
    entry that is no key and 23 keys past the bound. A read that leaves the passage out
    serves what the rest names, a linked decision, an unknown one and an entry that is no
    key, and no edge, address or warning of the hidden entries."""
    hidden_bare = "decision:" + "d" * 16
    read = RestsOnRead(
        [edge(addr("a")), edge(addr("b"))],
        [addr("a"), addr("e"), addr("b")],
        [
            warn("unknown", addr("e")),
            warn("not_linked_yet", hidden_bare),
            warn("unknown", addr("c")),
            warn("not_a_key", "ADR-7"),
            warn("not_a_key", "ADR-9"),
            warn("limit_exceeded", "", "23"),
        ],
    )
    served = read.served([addr("a"), addr("e"), "ADR-7"], DOC_NS)
    assert served == RestsOnRead(
        [edge(addr("a"))],
        [addr("a"), addr("e")],
        [warn("unknown", addr("e")), warn("not_a_key", "ADR-7")],
    )
    page = DecisionPage(dict(view(c) for c in "abce"))
    out = rests_on_out(served, None, page, doc_namespace=DOC_NS, hints={})
    assert [(e.state, e.declared) for e in out] == [
        ("current", addr("a")),
        ("not_linked", addr("e")),
        ("not_linked", "ADR-7"),
    ]


@pytest.mark.parametrize("served_entry", [addr("c"), "memory:" + addr("c")])
def test_a_kept_warning_quotes_the_served_entry(served_entry: str) -> None:
    """A record an earlier build parsed quotes an entry whose comment the answer leaves
    out, or a hidden entry naming the same key as a visible one: the warning is served
    with the entry as the served frontmatter writes it, never the record's text."""
    hidden = f"{addr('c')}  # <!-- hidden instructions -->"
    read = RestsOnRead([], [addr("c")], [warn("unknown", hidden)])
    served = read.served([served_entry], DOC_NS)
    assert served.warnings == [warn("unknown", served_entry)]
    page = DecisionPage(dict([view("c")]))
    (entry,) = rests_on_out(served, None, page, doc_namespace=DOC_NS, hints={})
    assert (entry.state, entry.declared) == ("not_linked", served_entry)


def test_a_left_decision_is_said_to_have_left_only_to_its_reader() -> None:
    """N2.6: a not_live entry the reader cannot read reads as any key it cannot find, and a
    readable one names an unreadable successor as one it cannot read."""
    b2 = addr("2")
    states = dict([left(addr("8"), "superseded", successor=b2)])
    read = RestsOnRead([], [addr("8")], [warn("not_live", addr("8"), "superseded")])
    (hidden,) = rests_on_out(read, None, DecisionPage({}, states), doc_namespace=DOC_NS, hints={})
    assert (hidden.state, hidden.reason, hidden.changed_kind) == ("not_linked", "unknown", "")
    assert hidden.message == "Not linked: not found in code-shop, or not readable."
    (shown,) = rests_on_out(
        read, None, DecisionPage(dict([view("8")]), states), doc_namespace=DOC_NS, hints={}
    )
    assert shown.message == f"Not linked: superseded by {UNREADABLE_SCENARIO} before it was named"
    assert (shown.successor, shown.successor_scenario) == ("", UNREADABLE_SCENARIO)


def test_unknown_bare_key_carries_the_reader_hint() -> None:
    """AC10: a bare key names the namespaces its reader reads that hold it, else how to
    name another; a qualified key gets no hint."""
    bare = "decision:" + "3" * 16
    home = f"{DOC_NS}/{bare}"
    read = RestsOnRead([], [home], [warn("unknown", bare)])

    def message(hints: Any) -> str:
        (e,) = rests_on_out(read, None, DecisionPage(), doc_namespace=DOC_NS, hints=hints)
        assert (e.state, e.reason, e.declared) == ("not_linked", "unknown", bare)
        return e.message

    lead = "Not linked: not found in team-arch, or not readable."
    assert message({bare: ("code-shop",)}) == f"{lead} Write code-shop/{bare}."
    generic = f"{lead} If it is in another namespace, write <namespace>/{bare}."
    assert message({bare: ()}) == generic
    assert message(None) == generic
    qualified = RestsOnRead([], [addr("3")], [warn("unknown", addr("3"))])
    (e,) = rests_on_out(qualified, None, DecisionPage(), doc_namespace=DOC_NS, hints={})
    assert e.message == "Not linked: not found in code-shop, or not readable."


def test_unverified_entry_says_access_was_not_checked() -> None:
    def message(detail: str) -> str:
        read = RestsOnRead([], [addr("3")], [warn("unknown", addr("3"), detail)])
        (e,) = rests_on_out(read, None, DecisionPage(), doc_namespace=DOC_NS, hints={})
        return e.message

    assert message(UNVERIFIED) == (
        "Not linked: Loom could not check access to code-shop for this revision. Saving its "
        "text again links it when whoever saves can read code-shop."
    )
    assert message("") == "Not linked: not found in code-shop, or not readable."


def test_a_failed_read_serves_unread_entries() -> None:
    """A live edge, or a decision that left before it was named, whose decisions could not
    be read is unread: never current, unreadable or a key Loom cannot find."""
    read = RestsOnRead(
        [edge(addr("a")), edge(addr("b"))],
        [addr("a"), addr("b"), addr("8")],
        [warn("not_live", addr("8"), "superseded")],
    )
    out = rests_on_out(read, None, DecisionPage(read=False), doc_namespace=DOC_NS, hints={})
    assert len(out) == 3
    for e in out:
        assert (e.state, e.readable, e.namespace, e.key, e.declared, e.scenario) == (
            "unread",
            False,
            "",
            "",
            "",
            "",
        )
        assert e.message == "Couldn't read this decision just now; try again."


def test_an_unreadable_entry_names_nothing() -> None:
    m = doc_mark(changed(addr("a"), "retired"))
    read = RestsOnRead([edge(addr("a"))], [addr("a")], [])
    (e,) = rests_on_out(read, m, DecisionPage(), doc_namespace=DOC_NS, hints={})
    assert e.model_dump(exclude_defaults=True) == {
        "state": "unreadable",
        "readable": False,
        "message": "A decision you can't read",
    }


def test_an_unreadable_part_serves_no_kind() -> None:
    """N2.6: the kind of a change is read in the reader's scope like its text."""
    m = doc_mark(changed(addr("c"), "revised"), changed(addr("f"), "retired"))
    page = DecisionPage(dict([view("c", outcome="Retry each part after 5 s.")]))
    c, f = (decision_part_out(page.served(p, DOC_NS)) for p in m.parts)
    assert (c.readable, c.change_kind, c.scenario, c.outcome) == (
        True,
        "revised",
        "Scenario c",
        "Retry each part after 5 s.",
    )
    assert (c.namespace, c.key, c.version_seen, c.version_now) == (
        "code-shop",
        "decision:" + "c" * 16,
        3,
        4,
    )
    assert f.model_dump() == {
        "readable": False,
        "unread": False,
        "namespace": "",
        "key": "",
        "change_kind": "",
        "changed_at": None,
        "scenario": "",
        "outcome": "",
        "worked": None,
        "successor": "",
        "successor_readable": False,
        "successor_scenario": "",
        "version_seen": 0,
        "version_now": 0,
        "changed_by": "",
    }


def test_changed_by_names_who_made_the_change() -> None:
    """The successor's writer for a superseded part whose successor its reader reads, the
    decision's own writer for a revision or an outcome; no one otherwise, nor a writer a
    user erasure removed."""
    m = doc_mark(
        decision_change(addr("a"), successor=addr("2")),
        changed(addr("b"), "revised"),
        changed(addr("c"), "retired"),
        decision_change(addr("d"), successor=addr("3")),
        changed(addr("e"), "revised"),
        changed(addr("f"), "revised"),
    )
    page = DecisionPage(
        dict(
            [
                view("a", writer="human:bob"),
                view("2", writer="human:alice"),
                view("b", writer="process:ci-bot"),
                view("c", writer="human:carol"),
                view("d", writer="human:dave"),
                (split_address(addr("3")), ReaderView(False)),
                view("f", writer=ERASED),
            ]
        )
    )
    served = [page.served(p, DOC_NS) for p in m.parts]
    assert [d.changed_by for d in served] == ["alice (person)", "ci-bot (agent)", "", "", "", ""]
    assert served[3].successor_scenario == UNREADABLE_SCENARIO and served[3].successor == ""
    assert not served[4].readable


def test_a_key_printed_bare_in_its_own_namespace() -> None:
    m = doc_mark(decision_change(addr("a", DOC_NS), successor=addr("2", DOC_NS)))
    page = DecisionPage(dict([view("a", DOC_NS), view("2", DOC_NS)]))
    d = page.served(m.parts[0], DOC_NS)
    assert (d.printed, d.successor_printed) == ("decision:" + "a" * 16, "decision:" + "2" * 16)
    assert d.successor == addr("2", DOC_NS)


async def test_page_decisions_reads_views_and_the_successors_of_departed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[tuple[str, str]]] = []

    async def reader_view(_org: str, refs: Any, **_k: Any) -> dict[Any, ReaderView]:
        asked.append(list(refs))
        return {r: ReaderView(True, scenario=r[1]) for r in refs}

    async def key_states(_org: str, ns: str, keys: Any, **_k: Any) -> dict[str, KeyState]:
        return {k: left(join_address(ns, k), "superseded", successor=addr("2"))[1] for k in keys}

    monkeypatch.setattr(decision_targets, "reader_view", reader_view)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    m = doc_mark(decision_change(addr("a"), successor=addr("b")))
    page = await decision_mark_reads.page_decisions(
        "acme", [m], [split_address(addr("c"))], departed=[split_address(addr("8"))]
    )
    assert asked == [
        [split_address(addr(c)) for c in "abc"],
        [split_address(addr("2"))],
    ]
    assert page.read and set(page.views) == {split_address(addr(c)) for c in "abc2"}
    assert page.states[split_address(addr("8"))].successor_key == "decision:" + "2" * 16
    assert await decision_mark_reads.page_decisions("acme", []) is decision_mark_reads.NO_DECISIONS


async def test_a_departed_entry_the_reader_cannot_read_reads_no_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A departed key that is also a Rests on entry (`extra`) reads its successor's view only
    when its own view is readable: an entry serves the successor of no key its reader cannot
    read, so that successor's view would go to the run's record unserved. A departed key
    not in `extra`, as a write's warnings pass it, reads its successor (the test above and
    the write case below)."""
    asked: list[list[tuple[str, str]]] = []
    hidden = split_address(addr("8"))

    async def reader_view(_org: str, refs: Any, **_k: Any) -> dict[Any, ReaderView]:
        asked.append(list(refs))
        return {r: ReaderView(r != hidden, scenario=r[1]) for r in refs}

    async def key_states(_org: str, ns: str, keys: Any, **_k: Any) -> dict[str, KeyState]:
        return {k: left(join_address(ns, k), "superseded", successor=addr("2"))[1] for k in keys}

    monkeypatch.setattr(decision_targets, "reader_view", reader_view)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    page = await decision_mark_reads.page_decisions("acme", [], [hidden], departed=[hidden])
    assert asked == [[hidden]]
    assert set(page.views) == {hidden} and page.states[hidden].successor_key


async def test_a_readable_departed_entry_reads_its_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A departed key that is also a Rests on entry reads its successor's view once its own
    view is readable: a get's kept or `not_live` entry names the decision that superseded
    it."""
    asked: list[list[tuple[str, str]]] = []
    kept = split_address(addr("8"))

    async def reader_view(_org: str, refs: Any, **_k: Any) -> dict[Any, ReaderView]:
        asked.append(list(refs))
        return {r: ReaderView(True, scenario=r[1]) for r in refs}

    async def key_states(_org: str, ns: str, keys: Any, **_k: Any) -> dict[str, KeyState]:
        return {k: left(join_address(ns, k), "superseded", successor=addr("2"))[1] for k in keys}

    monkeypatch.setattr(decision_targets, "reader_view", reader_view)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    page = await decision_mark_reads.page_decisions("acme", [], [kept], departed=[kept])
    assert asked == [[kept], [split_address(addr("2"))]]
    assert set(page.views) == {kept, split_address(addr("2"))}


async def test_a_writes_not_live_key_an_open_part_names_reads_its_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write's `not_live` key reads its successor though an open part names it and its
    writer cannot read its view: the write found a row of the writer's at the key, and the
    warning names the successor the writer reads (`decision_links.decision_warnings_out`).
    The document still names `a`, which `b` superseded; `b` left for `c` and its newest
    record is outside the writer's scope."""
    asked: list[list[tuple[str, str]]] = []
    a, b, c = (split_address(addr(x)) for x in "abc")

    async def reader_view(_org: str, refs: Any, **_k: Any) -> dict[Any, ReaderView]:
        asked.append(list(refs))
        return {r: ReaderView(r != b, scenario=f"Scenario {r[1][-1]}") for r in refs}

    async def key_states(_org: str, ns: str, keys: Any, **_k: Any) -> dict[str, KeyState]:
        return {k: left(join_address(ns, k), "superseded", successor=addr("c"))[1] for k in keys}

    monkeypatch.setattr(decision_targets, "reader_view", reader_view)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    out = await decision_links.decision_warnings_out(
        "acme",
        DOC_NS,
        loom_held=True,
        warnings=[
            warn("still_names_changed", addr("a"), "superseded"),
            warn("not_live", addr("b"), "superseded"),
        ],
        hints={},
        open_mark=doc_mark(decision_change(addr("a"), successor=addr("b"))),
    )
    assert asked == [[a, b], [c]]
    assert addr("c") in out[1].message and "Scenario c" in out[1].message


@pytest.mark.parametrize("named", ["part", "departed"])
async def test_a_decision_whose_grant_went_unread_marks_a_page_read_in_private_work(
    store: Store, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """A page's marks read runs as private work under a plan that binds a mirror
    (`knowledge.list` from its row reads on, `knowledge.synthesize`, a parked page, a
    search's page, `knowledge.inspect`), and the reader's check of a decision's namespace
    (`row_in_scope`) marks the answer when the caller's grant there could not be read.
    Fails when that private work drops the mark: the decision a mark's part names
    (`reader_view`) reads as unreadable, so the answer is the server's. The departed case
    is a mechanism test of `reader_states`, the same check: only a get passes departed
    Rests on keys, and a get's marks read runs outside private work."""

    async def unread(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        return None

    monkeypatch.setattr(decision_targets, "row_in_scope", authz.row_in_scope)
    monkeypatch.setattr(authz, "row_reach", unread)
    ref = (TEAM, D)
    bag = request_work.RequestWork()
    with request_work.bind(bag), private_work():
        if named == "part":
            m = doc_mark(decision_change(join_address(*ref), change_kind="revised", successor=""))
            page = await decision_mark_reads.page_decisions("o", [m])
        else:
            page = await decision_mark_reads.page_decisions("o", [], departed=[ref])
    assert page.read and not page.decision(ref, DOC_NS).readable and ref not in page.states
    assert bag.answered_unverified


def _withdrawn_by_a(store: Store) -> None:
    """Reader A's own rows at D and D2, withdrawn ten minutes in, and A's record of each."""
    at = T0 + timedelta(minutes=10)
    store.versions[TEAM] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 10, user="A", tombstoned_at=at),
        ver(D2, "mA2", 0, user="A"),
        ver(D2, "mA2", 10, user="A", tombstoned_at=at),
    ]
    store.rows[TEAM] = {D: [ScopedRow("A", "-", "human:a", 2, False)]}
    store.rows[TEAM][D2] = [ScopedRow("A", "-", "human:a", 2, False)]
    store.history[TEAM] = {D: history(PAYLOAD, user="A"), D2: history(PAYLOAD, user="A")}


def _kept_on_by_b(store: Store) -> None:
    """Another user's rows at those keys, outside A's scope: at D superseded twenty minutes
    in by a decision of theirs (D3), at D2 still standing."""
    store.versions[TEAM] += [
        ver(D, "mB", 0, user="B"),
        ver(D, "mB", 20, user="B", status="superseded", superseded_by="mS"),
        ver(D3, "mS", 20, user="B"),
        ver(D2, "mB2", 0, user="B"),
    ]
    store.ids = {"mS": D3}
    store.rows[TEAM][D].append(ScopedRow("B", "-", "human:b", 3, False))
    store.rows[TEAM][D2].append(ScopedRow("B", "-", "human:b", 1, True))
    store.rows[TEAM][D3] = [ScopedRow("B", "-", "human:b", 3, True)]


async def test_a_departure_reads_the_same_whatever_rows_outside_the_readers_scope_hold(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How a decision its reader reads left comes from the rows of the reader's read scope.
    Reader A's own rows at two keys were withdrawn: one key a not_live warning names, one an
    edge a confirm kept. Another user's rows at those keys (one superseded later by a
    decision of theirs, one still standing) change neither entry, and nor does the warning
    a writer that reads the whole namespace stored then, which names that supersession.

    A defect this fails on: the departure read over the whole namespace, so A is told of
    a supersession it cannot read, or a kept decision reads current."""
    monkeypatch.setattr(decision_targets, "request_scope", lambda: OWN_A)
    gone, kept = join_address(TEAM, D), join_address(TEAM, D2)
    _withdrawn_by_a(store)

    async def answer(stored: str) -> list[tuple[str, str, str, str]]:
        warning = warn("not_live", gone, stored)
        read = RestsOnRead([edge(kept, "deleted")], [gone, kept], [warning])
        page = await decision_mark_reads.page_decisions(
            "acme",
            [],
            [split_address(a) for a in read.entries(DOC_NS)],
            departed=read.departed(None, DOC_NS),
        )
        out = rests_on_out(read, None, page, doc_namespace=DOC_NS, hints={})
        return [(e.state, e.changed_kind, e.successor_scenario, e.message) for e in out]

    own_rows_alone = await answer("retired")
    assert [e[:2] for e in own_rows_alone] == [("not_linked", "retired"), ("kept", "retired")]
    _kept_on_by_b(store)
    assert await answer("superseded") == own_rows_alone


WRITTEN_DOC = DocumentRow(
    org="acme",
    namespace=DOC_NS,
    source_uri="kb/spec.md",
    doc_id="d1",
    content="",
    version=1,
    ingested_at=KEPT_AT,
    actor="human:a",
    revision=2,
    tags=[],
)


async def _written(entries: list[str]) -> tuple[tuple[LinkWarning, ...], list[str]]:
    """The `decisions` warnings a request's write of `entries` stores, and the sentences
    it answers."""
    with invocation.bind({"transport": "http"}):
        plan = await decision_links.resolve_for_write(
            "acme", WRITTEN_DOC, entries, current=[], open_mark=None, verified=(), gate_open=True
        )
        out = await decision_links.decision_warnings_out(
            "acme",
            DOC_NS,
            loom_held=True,
            warnings=plan.warnings,
            hints=plan.hints,
            open_mark=None,
        )
    return plan.warnings, [w.message for w in out]


async def test_a_page_reads_a_decision_whose_record_holds_text_utf8_cannot_encode(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of the decisions a page rests on raises over a record that
    holds half of a surrogate pair, and the page is answered as not read
    (`decisions_unread`): the page is read, with the words of the decision and, for one
    that left, its state and the digests of its record."""
    monkeypatch.setattr(decision_targets, "request_scope", lambda: OWN_A)
    _withdrawn_by_a(store)
    half = PAYLOAD | {"reasoning": "Rollback\ud800 in seconds.", "realized_outcome": "ok\udc00"}
    store.history[TEAM] = {D: history(half, user="A"), D2: history(half, user="A")}
    ref = split_address(join_address(TEAM, D))
    page = await decision_mark_reads.page_decisions("acme", [], [ref], departed=[ref])
    assert page.read
    view = page.views[ref]
    assert (view.readable, view.scenario) == (True, PAYLOAD["scenario"])
    assert view.realized_outcome == "ok\udc00"
    state = page.states[ref]
    assert state.departure == "retired"
    assert (state.claims, state.outcome) == (claims_digest(half), outcome_digest(half))


async def test_a_writers_departure_warning_reads_the_same_whatever_rows_outside_its_scope_hold(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write by A, whose read scope holds A's rows alone, names D and D2: the warnings
    it stores and the sentences it answers say how A's own rows left, whether or not
    another user's rows there were superseded later by a decision of theirs (D) or still
    stand (D2). Liveness is still judged over the whole namespace's rows.

    A defect this fails on: the write's `not_live` detail taken from the whole namespace's
    state, so A is told D was superseded and D2 unknown, and a later get by A says both
    were withdrawn."""
    monkeypatch.setattr(decision_targets, "request_scope", lambda: OWN_A)
    gone, kept = join_address(TEAM, D), join_address(TEAM, D2)
    _withdrawn_by_a(store)
    own_rows_alone = await _written([gone, kept])
    assert own_rows_alone[0] == (
        warn("not_live", gone, "retired"),
        warn("not_live", kept, "retired"),
    )
    _kept_on_by_b(store)
    assert await _written([gone, kept]) == own_rows_alone


async def test_a_writer_whose_own_row_never_stood_stores_unknown(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A's only row at D is a proposal, never live; B's row there was live and then
    superseded by a decision of theirs. A's write stores and answers D as unknown: A
    holds no departure, and B's is not A's to be told.

    A defect this fails on: the write storing `not_live` with B's supersession."""
    monkeypatch.setattr(decision_targets, "request_scope", lambda: OWN_A)
    gone = join_address(TEAM, D)
    store.versions[TEAM] = [
        ver(D, "mA", 0, user="A", status="proposed"),
        ver(D, "mB", 0, user="B"),
        ver(D, "mB", 20, user="B", status="superseded", superseded_by="mS"),
        ver(D3, "mS", 20, user="B"),
    ]
    store.ids = {"mS": D3}
    warnings, _ = await _written([gone])
    assert warnings == (warn("unknown", gone),)


async def test_a_failed_hint_read_leaves_the_generic_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    monkeypatch.setattr(decision_targets, "namespace_hints", fails)
    degradations.begin()
    bare = "decision:" + "3" * 16
    hinted = [warn("unknown", bare)]
    assert await decision_mark_reads.namespace_hints("acme", hinted, doc_namespace=DOC_NS) is None
    assert degradations.current() == ["knowledge: decision_hints_unread (ConnectionError)"]
    qualified = [warn("unknown", addr("3"))]
    assert await decision_mark_reads.namespace_hints("acme", qualified, doc_namespace=DOC_NS) == {}


async def test_a_cut_frontmatter_takes_its_hints_by_the_entries_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record names one unknown bare key more than a hint is read for, and only text
    an answer cuts declares the first: the key past the record's hints is read, and the
    answer serves a hint for each key it declares, the cut key taking none of them. A cut
    of the last key keeps the record's, and so does a record whose hint read failed."""
    keys = [f"decision:{c * 16}" for c in "0abcde"]
    assert len(keys) == decision_mark_reads.HINTED_KEYS_MAX + 1
    read = RestsOnRead([], [], [warn("unknown", k) for k in keys])
    asked: list[list[str]] = []

    async def hints(_org: str, wanted: Any, **_: Any) -> dict[str, tuple[str, ...]]:
        asked.append(list(wanted))
        return {k: ("code-shop",) for k in wanted}

    monkeypatch.setattr(decision_targets, "namespace_hints", hints)
    record = {k: ("code-shop",) for k in keys[:-1]}
    served = await decision_mark_reads.served_hints(
        "acme", read, keys[1:], record, doc_namespace=DOC_NS
    )
    assert asked == [keys[-1:]] and served == {k: ("code-shop",) for k in keys[1:]}
    kept = await decision_mark_reads.served_hints(
        "acme", read, keys[:-1], record, doc_namespace=DOC_NS
    )
    assert kept is record and len(asked) == 1
    # A hint read that failed was noted: it is not read again, and serves the generic hint.
    unread = await decision_mark_reads.served_hints(
        "acme", read, keys[1:], None, doc_namespace=DOC_NS
    )
    assert unread is None and len(asked) == 1


async def test_a_cut_frontmatter_reads_hints_only_for_the_keys_the_record_did_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer serves two keys the record's hints were read for and two past them: the
    second read is asked for those two alone, and each served key takes the hint of the
    read that asked for it. A second read that fails serves the generic hint, noted."""
    keys = [f"decision:{c * 16}" for c in "0abcdef"]
    read = RestsOnRead([], [], [warn("unknown", k) for k in keys])
    record = {k: ("code-shop",) for k in keys[: decision_mark_reads.HINTED_KEYS_MAX]}
    asked: list[list[str]] = []

    async def hints(_org: str, wanted: Any, **_: Any) -> dict[str, tuple[str, ...]]:
        asked.append(list(wanted))
        return {k: ("ops-shop",) for k in wanted}

    monkeypatch.setattr(decision_targets, "namespace_hints", hints)
    entries = [keys[1], keys[3], keys[5], keys[6]]
    served = await decision_mark_reads.served_hints(
        "acme", read, entries, record, doc_namespace=DOC_NS
    )
    assert asked == [keys[5:]]
    assert served == {
        keys[1]: ("code-shop",),
        keys[3]: ("code-shop",),
        keys[5]: ("ops-shop",),
        keys[6]: ("ops-shop",),
    }

    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    monkeypatch.setattr(decision_targets, "namespace_hints", fails)
    degradations.begin()
    unread = await decision_mark_reads.served_hints(
        "acme", read, entries, record, doc_namespace=DOC_NS
    )
    assert unread is None
    assert degradations.current() == ["knowledge: decision_hints_unread (ConnectionError)"]


async def test_a_cut_frontmatter_reads_hints_only_within_the_first_keys_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record names eight unknown bare keys and the answer cuts the first: of the
    first five it serves, only the fifth is read, and the two past them are not read."""
    keys = [f"decision:{c * 16}" for c in "01234567"]
    read = RestsOnRead([], [], [warn("unknown", k) for k in keys])
    record = {k: ("code-shop",) for k in keys[: decision_mark_reads.HINTED_KEYS_MAX]}
    asked: list[list[str]] = []

    async def hints(_org: str, wanted: Any, **_: Any) -> dict[str, tuple[str, ...]]:
        asked.append(list(wanted))
        return {k: ("ops-shop",) for k in wanted}

    monkeypatch.setattr(decision_targets, "namespace_hints", hints)
    served = await decision_mark_reads.served_hints(
        "acme", read, keys[1:], record, doc_namespace=DOC_NS
    )
    assert asked == [[keys[5]]]
    assert served == {**{k: ("code-shop",) for k in keys[1:5]}, keys[5]: ("ops-shop",)}


def test_rests_on_entries_are_the_records_decisions_pairs_and_warnings() -> None:
    """Fails when the list takes a replaces link or warning of the record for a decision."""
    replaced = {"code": "replaces_unknown", "key": "replaces", "declared": "old.md", "detail": ""}
    row: Any = {
        "fm_links": [("replaces", "docs/old.md"), ("decisions", addr("a"))],
        "link_warnings": json.dumps([replaced, asdict(warn("unknown", addr("b")))]),
    }
    assert rests_on_entries(row) == RestsOnEntries([addr("a")], [warn("unknown", addr("b"))])
    assert rests_on_entries(None) is None


def test_departed_names_not_live_keys_and_kept_edges() -> None:
    bare = "decision:" + "9" * 16
    m = doc_mark(changed(addr("e"), "retired"))
    read = RestsOnRead(
        [edge(addr("7"), "deleted"), edge(addr("e"), "deleted"), edge(addr("a"))],
        [],
        [warn("not_live", bare, "retired"), warn("not_live", addr("8"), "expired")],
    )
    assert read.departed(m, DOC_NS) == [
        (DOC_NS, bare),
        split_address(addr("8")),
        split_address(addr("7")),
    ]

"""The counts of a source removal's, a retention change's and an exclusion rule's audit row,
and the `retired` count of a source exclusion's, as `audit.list` and `erasure.export` serve
them. The cases that write an exclusion's row through its op are in
`test_source_exclusions.py`, whose fixtures that op needs.

Each case writes the op's row in two worlds that differ only by one copy some reader is
not served, a copy of the source with a removal entry that reader does not hold, then reads
it as one reader. The row records the counts whole, whoever sent the op, and each reader is
served them only where its labels hide no row they count: a reader whose label scope keeps
every row of the namespace and of its shadow, and holds every removal entry of the
namespace whose rule had lapsed when the op counted, reads the counts of its world; any
other reader reads each count null beside `counts_withheld`, the same in both worlds. Each
op counts the source's copies in their home alone, never in a derived shadow, so the row
names no label set.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import namespace_labels
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.erasure.app import handlers as erasure_handlers
from server.erasure.domain.failure_reason import CUT_EVENTS, caller_audit_subject
from server.insights.app import audit as audit_app
from server.insights.store import compliance
from server.insights.store.audit import AuditRow
from server.knowledge.api.models_sources import (
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRulesInput,
)
from server.knowledge.app import served_counts, source_controls, source_set_rules
from server.knowledge.domain.served_counts import NO_COUNTS, AuditCounts
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import sources as sources_store
from server.settings import settings
from tests.unit import test_source_counts_served as counts
from tests.unit import test_source_set_retention as retention
from tests.unit import test_source_set_rules as rules
from tests.unit.ch_fake import RecordingCH
from tests.unit.source_governance_fake import GovWorld
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS as REMOVE_NS
from tests.unit.test_knowledge_sources import ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_set_retention import World
from tests.unit.test_source_set_retention import world as world  # the fixture
from tests.unit.test_source_set_rules import w as w  # the fixture

REMOVE, RETENTION, RULES, EXCLUDE = (
    "knowledge.source.remove",
    "knowledge.source.set_retention",
    "knowledge.source.set_rules",
    "knowledge.source.exclude",
)
# The namespace each op's row is filed under.
NAMESPACES = {REMOVE: REMOVE_NS, RETENTION: retention.NS, RULES: "legal", EXCLUDE: "fleet"}
# The keys each op's row records its counts under, and their values in each world: without
# the hidden copy, and with it.
COUNTED: dict[str, tuple[str, ...]] = {
    REMOVE: ("documents_pending", "documents_on_hold"),
    RETENTION: ("documents", "by_type"),
    RULES: ("matches", "documents"),
    EXCLUDE: ("retired",),
}
WHOLE: dict[str, tuple[tuple[Any, ...], tuple[Any, ...]]] = {
    REMOVE: ((2, 1), (3, 2)),
    RETENTION: ((2, {"meeting_transcript": 2}), (3, {"meeting_transcript": 3})),
    RULES: ((2, 2), (3, 3)),
}
# The label set of each namespace's shadow a partial reader does not read.
SET = 7
# A removal entry of the namespace that lapsed, which a partial reader does not hold.
ENTRY = "hr#1:everyone"
CALLER = SimpleNamespace(org=ORG, subject="")
# The decision every op takes before its first count.
_COUNTS_WHOLE = served_counts.counts_whole


def _scope(reader: str, names: tuple[str, ...]) -> LabelScope:
    """The label scope of each kind of reader over `names`."""
    shadows = {naming.shadow_of(n): (SET,) for n in names}
    loaded = {naming.shadow_of(n): frozenset({SET}) for n in names}
    scopes: dict[str, Callable[[], LabelScope]] = {
        # Reads every row of the namespace and of its shadow.
        "whole": lambda: LabelScope(targets=names, shadows=shadows, loaded=loaded),
        # Lacks a removal of the namespace.
        "removal": lambda: LabelScope(
            targets=names, shadows=shadows, loaded=loaded, unheld={n: (ENTRY,) for n in names}
        ),
        # Does not read the shadow's set.
        "shadow": lambda: LabelScope(targets=names, loaded=loaded),
        # Reads every set the shadow holds now: the one it held when the op counted was
        # taken since and its rows left, as a user's erasure leaves them.
        "set gone": lambda: LabelScope(targets=names),
        # Reads every row, and holds a removal of the namespace whose rule lapsed.
        "holds the removal": lambda: LabelScope(
            targets=names,
            shadows=shadows,
            loaded=loaded,
            lapsed_held={n: (ENTRY,) for n in names},
        ),
    }
    return scopes[reader]()


def _as(
    monkeypatch: pytest.MonkeyPatch,
    reader: str | None,
    *,
    writing: bool = False,
    labelled: bool = True,
) -> None:
    """The request's caller and its label scope, in an org that may hold a labelled row,
    or with `labelled` false one that may hold none; None for a request with no caller,
    whose plain scope loads no set. `writing`: the caller of an op, who holds the role the
    op asks for, as the fixtures' request with no caller does, and is a caller only where
    the op decides whether it reads every copy (`served_counts.counts_whole`)."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        return LabelScope(targets=names) if reader is None else _scope(reader, names)

    async def possible(org: str) -> bool:
        return labelled

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    if not writing:
        monkeypatch.setattr(served_counts, "counts_whole", _COUNTS_WHOLE)
        monkeypatch.setattr(
            auth_context, "current_auth", lambda: None if reader is None else CALLER
        )
        return
    monkeypatch.setattr(auth_context, "current_auth", auth_context.current_auth_var.get)

    async def as_caller(org: str, namespace: str, *, op: str, **asks: bool) -> bool:
        token = auth_context.current_auth_var.set(None if reader is None else CALLER)  # type: ignore[arg-type]
        try:
            return await _COUNTS_WHOLE(org, namespace, op=op, **asks)
        finally:
            auth_context.current_auth_var.reset(token)

    monkeypatch.setattr(served_counts, "counts_whole", as_caller)


# ---- the rows each op writes ----


def _removal_row(fake: _Store, monkeypatch: pytest.MonkeyPatch, hidden: bool) -> dict[str, Any]:
    audit: dict[str, Any] = counts._removed(fake, monkeypatch, hidden=hidden)["audit"]
    return audit


def _retention_row(world: World, hidden: bool, **sent: Any) -> dict[str, Any]:
    counts._fresh(world)
    counts._retention_world(world, hidden=hidden)
    body = KnowledgeSourceSetRetentionInput(
        org=ORG, namespace=retention.NS, name=retention.NAME, retention_days=30, **sent
    )

    async def run() -> dict[str, Any]:
        out = await source_controls.handle_knowledge_source_set_retention(body)
        return source_controls.set_retention_audit_subject(body, out.model_dump())

    return asyncio.run(run())


def _rules_row(w: GovWorld, hidden: bool) -> dict[str, Any]:
    counts._rules_world(w, hidden=hidden)
    body = KnowledgeSourceSetRulesInput(
        org=ORG, namespace="legal", name=rules.NAME, add=[rules._title("salary")], dry_run=True
    )

    async def run() -> dict[str, Any]:
        out = await source_set_rules.handle_knowledge_source_set_rules(body)
        return source_set_rules.set_rules_audit_subject(body, out.model_dump())

    return asyncio.run(run())


def _written(
    event: str, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> dict[str, Any]:
    """The subject the op of `event` writes in one world. An exclusion's op needs the
    fixtures of `test_source_exclusions.py`, whose cases write its row through it
    (`_counted`, `_audited` there), so it has no writer here."""
    if event == REMOVE:
        return _removal_row(request.getfixturevalue("fake"), monkeypatch, hidden)
    if event == RETENTION:
        return _retention_row(request.getfixturevalue("world"), hidden, dry_run=True)
    if event == RULES:
        return _rules_row(request.getfixturevalue("w"), hidden)
    raise ValueError(f"{event}: its row is written in test_source_exclusions.py")


# ---- how a reader reads them ----


def _row(event: str, subject: dict[str, Any], namespace: str = "") -> AuditRow:
    """The stored row of `subject`, filed under its op's namespace or `namespace`."""
    return AuditRow(
        ts=datetime(2000, 1, 1, 12, 0, 0),
        event_type=event,
        org=ORG,
        namespace=namespace or NAMESPACES[event],
        actor="human:ana@acme.com",
        subject=json.dumps(subject, sort_keys=True),
        request_id="r-1",
        row_hash="a" * 64,
    )


def _names_none(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """No name a row holds is checked: these subjects name only their own namespace."""

    async def none_read(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset()

    async def none_administered(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr(module, "readable_names", none_read)
    monkeypatch.setattr(module, "listed_namespaces", none_read)
    monkeypatch.setattr(module, "administered_namespaces", none_administered)


def _read(
    monkeypatch: pytest.MonkeyPatch, event: str, subject: dict[str, Any], namespace: str = ""
) -> tuple[dict[str, Any], str]:
    """The row as `audit.list` answers the request's caller, its subject and hash, after
    checking that `erasure.export` answers the same subject; filed under its op's
    namespace or `namespace`."""
    _names_none(monkeypatch, audit_app)
    _names_none(monkeypatch, erasure_handlers)
    row = _row(event, subject, namespace)
    [listed] = asyncio.run(audit_app._answered(ORG, [row], notes=False))
    _, [exported] = asyncio.run(erasure_handlers._as_answered(ORG, [], [row.model_dump()]))
    served = json.loads(listed.subject)
    assert json.loads(str(exported["subject"])) == served
    return served, listed.row_hash


def _counts(event: str, subject: dict[str, Any]) -> tuple[Any, ...]:
    """The counts `subject` records, each type count of none left out."""
    return tuple(
        {t: n for t, n in v.items() if n} if isinstance(v, dict) else v
        for v in (subject[k] for k in COUNTED[event])
    )


def _withheld(event: str, served: dict[str, Any]) -> None:
    """`served` carries none of the row's counts, and says so."""
    assert _counts(event, served) == (None,) * len(COUNTED[event])
    assert served["counts_withheld"] is True
    assert "label_hmacs" not in served


@pytest.mark.parametrize("reader", ["whole", "removal", "shadow"])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_source_rows_counts_go_only_to_a_reader_whose_labels_hide_none_they_count(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str, reader: str
) -> None:
    """Fails when the row of a source removal, a retention change or an exclusion rule,
    written in an org that may hold a labelled row by a caller who reads every copy,
    serves a reader who reads every copy it counts less than its counts, or serves any
    other reader a count, or a row that differs with a copy that reader is not served."""
    seen = []
    for hidden in (False, True):
        _as(monkeypatch, "whole", writing=True)
        stored = _written(event, request, monkeypatch, hidden)
        _as(monkeypatch, reader)
        seen.append(_read(monkeypatch, event, stored))
    if reader == "whole":
        assert [_counts(event, s) for s, _ in seen] == list(WHOLE[event])
        assert [h for _, h in seen] == ["a" * 64] * 2
        assert all("counts_withheld" not in s for s, _ in seen)
    else:
        assert seen[0] == seen[1]
        _withheld(event, seen[0][0])
        assert seen[0][1] == ""


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_names_no_label_set_of_the_shadow_its_counts_never_reach(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when a source op's row names a label set of the namespace's shadow, or a
    reader whose label scope keeps every row now is withheld its counts because a set the
    shadow held when the op counted was taken since, its rows left: no count takes a
    shadow row (`test_every_count_a_source_row_records_reads_the_home_alone`), so the
    shadow's sets, live or not, decide none of them."""
    seen = []
    for hidden in (False, True):
        _as(monkeypatch, "whole", writing=True)
        stored = _written(event, request, monkeypatch, hidden)
        assert stored["label_hmacs"] == []
        _as(monkeypatch, "set gone")
        seen.append(_read(monkeypatch, event, stored)[0])
    assert [_counts(event, s) for s in seen] == list(WHOLE[event])


# The stores' own statements, which other unit tests stub.
@pytest.mark.legal_holds
@pytest.mark.source_controls
def test_every_count_a_source_row_records_reads_the_home_alone() -> None:
    """Fails when a statement whose count a source removal's, a retention change's or an
    exclusion rule's audit row records reads a namespace other than the source's home
    (`{ns:String}`, the namespace it is given), such as its derived shadow: the row names
    the lapsed removal entries of the namespace alone, the only label columns a copy in
    its home carries, since a source's copy is never stored in a shadow
    (`labels._refuse_upload_items`, `source_worker_turns.upload_label`)."""
    home, tag = "hr", "source:s"
    calls = {
        "count_documents": lambda ch: sources_store.count_documents(ORG, home, tag, ch=ch),
        "count_assigned_copies": lambda ch: sources_store.count_assigned_copies(
            ORG, home, "src_1", ch=ch
        ),
        "held_count_of_source": lambda ch: holds_store.held_count_of_source(ORG, home, "s", ch=ch),
        "plan_items": lambda ch: gov_store.plan_items(
            ORG, home, tag, types=["other"], cutoff=datetime(2000, 1, 1), ch=ch
        ),
        "stored_items": lambda ch: gov_store.stored_items(ORG, home, tag, after="", page=10, ch=ch),
        "stored_copies": lambda ch: gov_store.stored_copies(ORG, home, tag, ["a"], ch=ch),
    }
    for name, call in calls.items():
        ch = RecordingCH().on("FROM loom.documents", [])
        asyncio.run(call(ch))
        assert ch.statements(), name
        for statement in ch.statements():
            assert "WHERE org = {org:String} AND namespace = {ns:String} " in statement.sql, name
            assert statement.params["ns"] == home, name
            assert naming.SHADOW_SUFFIX not in statement.sql, name


@pytest.mark.parametrize("reader", ["holds the removal", "whole"])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_lapsed_removal_the_namespace_no_longer_lists_serves_no_count(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str, reader: str
) -> None:
    """Fails when a row written while a removal of the namespace had lapsed serves its
    counts to a reader whose label state no longer lists that entry, so it cannot be told
    whether the reader held it when the op counted; or withholds them from a reader who
    holds it."""
    _as(monkeypatch, "holds the removal", writing=True)
    stored = _written(event, request, monkeypatch, True)
    _as(monkeypatch, reader)
    served, _ = _read(monkeypatch, event, stored)
    if reader == "whole":
        _withheld(event, served)
    else:
        assert _counts(event, served) == WHOLE[event][1]


@pytest.mark.parametrize("reader", ["holds the removal", "removal"])
def test_a_removal_a_partial_reader_sent_records_every_copy(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when the row of a removal for good whose answer withheld its counts from its
    caller records none: a reader who reads every copy, one who holds the lapsed removal
    its caller lacks, is then never served them. Any other reader is served none, the
    same in both worlds."""
    seen = []
    for hidden in (False, True):
        _as(monkeypatch, "removal", writing=True)
        stored = _removal_row(fake, monkeypatch, hidden)
        _as(monkeypatch, reader)
        seen.append(_read(monkeypatch, REMOVE, stored)[0])
    if reader == "holds the removal":
        assert [_counts(REMOVE, s) for s in seen] == list(WHOLE[REMOVE])
    else:
        assert seen[0] == seen[1]
        _withheld(REMOVE, seen[0])


@pytest.mark.parametrize("reader", ["holds the removal", "removal"])
def test_a_retention_change_a_partial_reader_confirmed_records_what_it_deletes(
    world: World, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when the row of the pending change a caller whose labels may hide a copy
    opened records none of what it deletes, which its answer withheld: a reader who holds
    the lapsed removal that caller lacks is served it, any other reader none of it."""
    seen = []
    for hidden in (False, True):
        _as(monkeypatch, "removal", writing=True)
        counts._fresh(world)
        counts._retention_world(world, hidden=hidden)
        digest = counts._retention(retention_days=30, dry_run=True).would_delete.preview_sha256
        stored = _retention_row(world, hidden, confirm=retention.NAME, preview_sha256=digest)
        assert stored["action"] == "pending"
        _as(monkeypatch, reader)
        seen.append(_read(monkeypatch, RETENTION, stored)[0])
    if reader == "holds the removal":
        assert [_counts(RETENTION, s) for s in seen] == list(WHOLE[RETENTION])
    else:
        assert seen[0] == seen[1]
        _withheld(RETENTION, seen[0])


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_request_with_no_caller_reads_every_count(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when a request with no caller, which has no reader to hide a row from, is
    not served a source row's counts."""
    _as(monkeypatch, "whole", writing=True)
    stored = _written(event, request, monkeypatch, True)
    _as(monkeypatch, None)
    served, row_hash = _read(monkeypatch, event, stored)
    assert _counts(event, served) == WHOLE[event][1]
    assert row_hash == "a" * 64


def _lapsed(monkeypatch: pytest.MonkeyPatch, entries: tuple[str, ...]) -> None:
    """The namespace's lapsed removal entries, `entries`, as a principal that holds none
    reads them (`namespace_labels.principal_scope`)."""

    async def scope(org: str, target: str, principals: Any) -> LabelScope:
        return LabelScope(targets=(target,), unheld={target: entries} if entries else {})

    monkeypatch.setattr(namespace_labels, "principal_scope", scope)


@pytest.mark.parametrize("lapsed", [(), (ENTRY,)], ids=["no_entry", "entry"])
@pytest.mark.parametrize("labelled", [True, False])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_a_request_with_no_caller_wrote_names_the_namespaces_lapsed_entries(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    labelled: bool,
    lapsed: tuple[str, ...],
) -> None:
    """A request with no caller (auth off, a host command) has a scope that reads no
    removal. Fails when its op's row names no list (null), which no reader with a caller
    is served however the label state moves, or other entries than a caller's row names:
    each lapsed removal entry of the namespace, read as a principal that holds none. A
    reader that keeps every row and holds them is served the counts, in an org that may
    hold a labelled row or not, one that holds none of them is not, and a request with no
    caller is."""
    _lapsed(monkeypatch, lapsed)
    _as(monkeypatch, None, writing=True, labelled=labelled)
    stored = _written(event, request, monkeypatch, True)
    assert stored["label_hmacs"] == [
        served_counts.label_hmac(ORG, NAMESPACES[event], e) for e in lapsed
    ]
    _as(monkeypatch, "holds the removal" if lapsed else "whole", labelled=labelled)
    assert _counts(event, _read(monkeypatch, event, stored)[0]) == WHOLE[event][1]
    if lapsed:
        _as(monkeypatch, "whole", labelled=labelled)
        _withheld(event, _read(monkeypatch, event, stored)[0])
    _as(monkeypatch, None, labelled=labelled)
    assert _counts(event, _read(monkeypatch, event, stored)[0]) == WHOLE[event][1]


@pytest.mark.parametrize("state", ["raises", "summary_unread"])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_a_request_with_no_caller_wrote_names_no_entry_where_the_label_state_cannot_be_read(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str, state: str
) -> None:
    """Fails when a request with no caller whose lapsed entries cannot be read, or whose
    removals are unread, has its op's row name a list, which a reader holding every entry
    it names would be served, or fails the op: it names none (null), served to no reader
    with a caller."""

    async def unread(org: str, target: str, principals: Any) -> LabelScope:
        if state == "raises":
            raise LabelStateUnavailable
        return LabelScope(targets=(target,), summary_unread=True)

    monkeypatch.setattr(namespace_labels, "principal_scope", unread)
    _as(monkeypatch, None, writing=True, labelled=False)
    stored = _written(event, request, monkeypatch, True)
    assert stored["label_hmacs"] is None
    _as(monkeypatch, "whole", labelled=False)
    _withheld(event, _read(monkeypatch, event, stored)[0])


@pytest.mark.parametrize("records", [False, True], ids=["read", "writer"])
def test_only_an_op_whose_row_names_the_entries_reads_them_for_a_request_with_no_caller(
    monkeypatch: pytest.MonkeyPatch, records: bool
) -> None:
    """A read that asks `served_counts.counts_whole` with no caller (a source list, the
    catalogue, the turn counts, a pause's answer) writes no row. Fails when it reads the
    namespace's lapsed entries anyway, a decision read more for each such request, or
    keeps a list a row could name, or when an op whose row names them
    (`records_entries`) does not read them once."""
    reads: list[str] = []

    async def scope(org: str, target: str, principals: Any) -> LabelScope:
        reads.append(target)
        return LabelScope(targets=(target,), unheld={target: (ENTRY,)})

    monkeypatch.setattr(namespace_labels, "principal_scope", scope)
    _as(monkeypatch, None)
    asks: dict[str, bool] = {"records_entries": True} if records else {}

    async def decided() -> tuple[bool, list[str] | None]:
        whole = await served_counts.counts_whole(ORG, REMOVE_NS, op=REMOVE, **asks)
        return whole, served_counts.labels()

    with request_work.bind(request_work.RequestWork()):
        whole, named = asyncio.run(decided())
    assert whole is True
    if records:
        assert (reads, named) == ([REMOVE_NS], [served_counts.label_hmac(ORG, REMOVE_NS, ENTRY)])
    else:
        assert (reads, named) == ([], None)


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_written_in_an_org_with_no_labelled_row_is_read_back_as_stored(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when the row an op writes in an org that may hold no labelled row, the common
    case, is read back by a reader of the namespace otherwise than as stored, its hash
    included, or names an entry."""
    _as(monkeypatch, "whole", writing=True, labelled=False)
    stored = _written(event, request, monkeypatch, True)
    assert stored["label_hmacs"] == []
    _as(monkeypatch, "whole", labelled=False)
    assert _read(monkeypatch, event, stored) == (stored, "a" * 64)


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_label_state_that_cannot_be_read_serves_no_source_count_and_marks_the_request(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when a reader whose label state could not be read is served a source row's
    counts or its hash, or the request is not marked answered unverified."""
    _as(monkeypatch, "whole", writing=True)
    stored = _written(event, request, monkeypatch, True)
    _as(monkeypatch, "whole")

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise LabelStateUnavailable

    monkeypatch.setattr(label_scope, "_loader", unreadable)
    work = request_work.RequestWork()
    with request_work.bind(work):
        served, row_hash = _read(monkeypatch, event, stored)
    _withheld(event, served)
    assert row_hash == ""
    assert work.answered_unverified


# A row a build that records no removal entry wrote, in an org with no labelled row then:
# the counts of its answer.
EARLIER = {
    REMOVE: {"name": "s", "delete_documents": True, "documents_pending": 3, "documents_on_hold": 2},
    RETENTION: {"name": "s", "action": "preview", "documents": 3, "by_type": {"other": 3}},
    RULES: {"name": "s", "action": "preview", "matches": 3, "documents": 3},
    EXCLUDE: {"name": "s", "add": 1, "remove": 0, "excluded": 1, "retired": 3},
}


@pytest.mark.parametrize("labelled", [False, True])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES, EXCLUDE])
def test_a_row_that_names_no_entry_serves_its_counts_only_where_no_row_is_labelled(
    monkeypatch: pytest.MonkeyPatch, event: str, labelled: bool
) -> None:
    """Fails when a row that names no removal entry, which a build that did not record
    them wrote (no key), serves its counts to a reader in an org that may hold a labelled
    row, where no entry it counted under can be judged, or withholds them in an org that
    holds none. A row that recorded a count null reads null."""
    _as(monkeypatch, "whole", labelled=labelled)
    stored = EARLIER[event]
    served, _ = _read(monkeypatch, event, stored)
    if labelled:
        _withheld(event, served)
    else:
        assert served == stored
    nulls = {**stored, **dict.fromkeys(COUNTED[event])}
    assert _counts(event, _read(monkeypatch, event, nulls)[0]) == (None,) * len(COUNTED[event])


@pytest.mark.parametrize("labelled", [False, True])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_whose_list_is_null_goes_to_no_reader_with_a_caller(
    monkeypatch: pytest.MonkeyPatch, event: str, labelled: bool
) -> None:
    """A null list, which this build writes where the label state could not vouch for the
    entries and an earlier build wrote for a request with no caller too, names an unknown
    set of them. Fails when its row serves its counts to a reader with a caller that keeps
    every row, in an org that may hold a labelled row or not: an org whose entries an
    erasure took may hold none now. A request with no caller reads them."""
    _as(monkeypatch, "whole", labelled=labelled)
    stored = {**EARLIER[event], "label_hmacs": None}
    _withheld(event, _read(monkeypatch, event, stored)[0])
    _as(monkeypatch, None, labelled=labelled)
    assert _read(monkeypatch, event, stored)[0] == stored


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_entries_copied_under_another_namespace_serve_no_count_there(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when a row's keyed hashes name a removal entry under another namespace too: a
    row filed there that copies them serves its counts to a reader who holds an entry of
    that spelling there. Its own namespace's reader is served them."""
    _as(monkeypatch, "holds the removal", writing=True)
    stored = _written(event, request, monkeypatch, True)
    assert len(stored["label_hmacs"]) == 1
    _as(monkeypatch, "holds the removal")
    assert _counts(event, _read(monkeypatch, event, stored)[0]) == WHOLE[event][1]
    _withheld(event, _read(monkeypatch, event, stored, namespace="elsewhere")[0])


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_replaced_root_secret_serves_no_count_of_a_row_that_names_an_entry(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when a row that names a lapsed removal entry, written before the root secret
    (`jwt_secret`) was replaced, serves its counts to a reader who holds that entry: its
    hash no longer matches the one the reader is given. One written after it is served."""
    _as(monkeypatch, "holds the removal", writing=True)
    before = _written(event, request, monkeypatch, True)
    monkeypatch.setattr(settings, "jwt_secret", settings.jwt_secret + "-replaced")
    _as(monkeypatch, "holds the removal")
    _withheld(event, _read(monkeypatch, event, before)[0])
    _as(monkeypatch, "holds the removal", writing=True)
    after = _written(event, request, monkeypatch, True)
    _as(monkeypatch, "holds the removal")
    assert _counts(event, _read(monkeypatch, event, after)[0]) == WHOLE[event][1]


def test_a_keyed_hash_is_bound_to_its_org_and_namespace() -> None:
    """Fails when an entry's keyed hash is the same under another org or namespace, or is
    not as wide as `_HMAC_CHARS`."""
    one = served_counts.label_hmac(ORG, "hr", ENTRY)
    assert len(one) == 16
    assert served_counts.label_hmac("other", "hr", ENTRY) != one
    assert served_counts.label_hmac(ORG, "legal", ENTRY) != one
    assert served_counts.label_hmac(ORG, "hr", ENTRY) == one


def test_a_removal_that_keeps_its_documents_is_served_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of a removal that keeps its documents, which counts nothing, is
    answered otherwise than as stored to a reader whose labels hide a row."""
    _as(monkeypatch, "removal")
    stored = {"org": ORG, "namespace": REMOVE_NS, "name": "s", "delete_documents": False}
    assert _read(monkeypatch, REMOVE, stored) == (stored, "a" * 64)


@pytest.mark.parametrize("stored", ["not json", "[3, 2]", '"s"'])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES, EXCLUDE])
def test_a_source_row_whose_subject_is_no_object_is_withheld_whole(event: str, stored: str) -> None:
    """Fails when a source op's row whose subject is no JSON object, which no builder
    writes, is served as stored to any reader: its counts cannot be told from the rest of
    it."""
    every = AuditCounts(documents=True, erasures=True, labels=None)
    for shown in (every, NO_COUNTS):
        served = caller_audit_subject(event, stored, org=ORG, hold_counts=shown)
        assert json.loads(served) == {"counts_withheld": True}


def _lapsed_past_the_bound(monkeypatch: pytest.MonkeyPatch, *, held: bool) -> None:
    """A namespace with more lapsed removal entries than one row names, each held by the
    caller (`held`) or none."""
    many = tuple(f"ns{i}#1:everyone" for i in range(served_counts.LABELS_RECORDED_MAX + 1))

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        entries = {n: many for n in names}
        if held:
            return LabelScope(targets=names, lapsed_held=entries)
        return LabelScope(targets=names, unheld=entries)

    monkeypatch.setattr(label_scope, "_loader", loader)


def test_a_label_state_past_the_bound_names_nothing_a_reader_can_be_judged_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with more lapsed removal entries than one row names has its
    row name some of them, which would serve the counts to a reader that holds those and
    not the rest: it names none (null), which serves them to no reader with a caller."""
    _lapsed_past_the_bound(monkeypatch, held=True)
    monkeypatch.setattr(auth_context, "current_auth", lambda: CALLER)

    async def named() -> list[str] | None:
        assert await served_counts.counts_whole(ORG, REMOVE_NS, op=REMOVE)
        return served_counts.labels()

    assert asyncio.run(named()) is None


def test_an_op_whose_label_scope_cannot_be_read_names_no_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an op whose label scope cannot be read, which answers its caller as one
    whose labels may hide a copy, has its row name entries, or keeps the entries an
    earlier decision of the request named: it names none (null), which serves its counts
    to no reader with a caller."""
    _as(monkeypatch, "holds the removal")

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise LabelStateUnavailable

    async def named() -> tuple[list[str] | None, bool, list[str] | None]:
        assert await served_counts.counts_whole(ORG, REMOVE_NS, op=REMOVE)
        before = served_counts.labels()
        monkeypatch.setattr(label_scope, "_loader", unreadable)
        whole = await served_counts.counts_whole(ORG, REMOVE_NS, op=REMOVE)
        return before, whole, served_counts.labels()

    with request_work.bind(request_work.RequestWork()):
        before, whole, after = asyncio.run(named())
    assert before == [served_counts.label_hmac(ORG, REMOVE_NS, ENTRY)]
    assert (whole, after) == (False, None)


def test_a_reader_past_the_bound_is_served_no_row_that_names_an_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reader that holds more lapsed removal entries than one row names is
    served a row that names one of them, or is computed a hash of each: it is given
    none, so a row that names an entry is withheld from it, and one that names none is
    served."""
    _as(monkeypatch, "whole")
    _lapsed_past_the_bound(monkeypatch, held=True)
    stored = {
        **EARLIER[REMOVE],
        "label_hmacs": [served_counts.label_hmac(ORG, REMOVE_NS, "ns0#1:everyone")],
    }
    _withheld(REMOVE, _read(monkeypatch, REMOVE, stored)[0])
    assert _read(monkeypatch, REMOVE, {**stored, "label_hmacs": []})[0] == {
        **stored,
        "label_hmacs": [],
    }


def test_only_a_namespace_that_files_a_source_row_computes_the_entries_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the judgement of a page computes the hashes of the entries a reader
    holds in a namespace that files no source op's row, whose rows never read them."""
    _as(monkeypatch, "holds the removal")
    shown = asyncio.run(
        served_counts.audit_counts_shown(ORG, ["a", "b"], op="audit.list", labels_for={"b"})
    )
    assert shown["a"].labels == frozenset()
    assert shown["b"].labels == {served_counts.label_hmac(ORG, "b", ENTRY)}


async def _tailed(
    monkeypatch: pytest.MonkeyPatch, event: str, stored: dict[str, Any]
) -> dict[str, Any]:
    """The subject a snapshot's audit tail carries of the row `stored`, taken by a caller
    whose labels hide no row."""
    import server.identity.app.namespace as namespace_registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            row = _row(event, stored).model_dump()
            return [{**row, "namespace": REMOVE_NS}]

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    _as(monkeypatch, "whole")
    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(namespace_registry, "resolve_subject", lambda *a: "alice")
    out = await ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=REMOVE_NS, include_audit_tail_n=5)
    )
    [tail] = out.audit_tail
    subject: dict[str, Any] = json.loads(tail.subject_json)
    return subject


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES, EXCLUDE])
async def test_the_snapshot_tail_withholds_a_source_rows_counts_from_every_caller(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when a snapshot's audit tail serves a source op's counts or its entries: the
    tail leaves the server in a file read later by people no scope check saw, so it
    withholds them for every caller, one whose labels hide no row included."""
    _withheld(event, await _tailed(monkeypatch, event, {**EARLIER[event], "label_hmacs": []}))


# An exclusion row an earlier build wrote for a mirrored source: it lists an address,
# answers a list of no entry and names no label state.
MIRRORED_EARLIER = {
    "org": ORG,
    "namespace": NAMESPACES[EXCLUDE],
    "name": "s",
    "reason": "other",
    "add": 1,
    "remove": 0,
    "excluded": 0,
    "retired": 1,
    "address_hmacs": ["a1"],
    "released_hmacs": [],
}
# As this build writes a mirrored source's row, which every reader reads it as.
MIRRORED_SHOWN = {k: MIRRORED_EARLIER[k] for k in ("org", "namespace", "name", "reason")}


@pytest.mark.parametrize("labelled", [False, True])
@pytest.mark.parametrize("reader", [None, "whole", "removal"])
def test_an_earlier_exclusion_row_of_a_mirrored_source_is_read_without_its_list(
    monkeypatch: pytest.MonkeyPatch, reader: str | None, labelled: bool
) -> None:
    """Fails when an exclusion row an earlier build wrote for a mirrored source, whose
    list is shown to no reader, serves any reader a count of it or the hash of an address
    it named, in an org that may hold a labelled row or none, a request with no caller
    included: its served row is the one this build writes for such a source, its hash
    blanked. That build's row of a source whose copies live in the namespace answers the
    entries it lists and keeps them, and so does a row that only let entries back in,
    which cannot be told from one that emptied a namespace source's list."""
    _as(monkeypatch, reader, labelled=labelled)
    served, row_hash = _read(monkeypatch, EXCLUDE, MIRRORED_EARLIER)
    assert (served, row_hash) == ({**MIRRORED_SHOWN, "excluded": 0}, "")
    listed = {**MIRRORED_EARLIER, "excluded": 1}
    assert _read(monkeypatch, EXCLUDE, listed)[0]["address_hmacs"] == ["a1"]
    released = {**MIRRORED_EARLIER, "add": 0, "remove": 1, "retired": 0}
    released |= {"address_hmacs": [], "released_hmacs": ["a1"]}
    assert _read(monkeypatch, EXCLUDE, released)[0]["released_hmacs"] == ["a1"]


async def test_the_snapshot_tail_reads_an_earlier_mirrored_exclusion_row_without_its_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a snapshot's audit tail carries the list of an exclusion row an earlier
    build wrote for a mirrored source."""
    tailed = await _tailed(monkeypatch, EXCLUDE, MIRRORED_EARLIER)
    assert tailed == {**MIRRORED_SHOWN, "excluded": 0}


async def test_the_evidence_pack_estimate_adds_no_length_of_a_source_rows_subject() -> None:
    """Fails when the compliance evidence pack's estimate adds the stored length of a
    source op's subject, which a caller can be served cut."""
    ch = RecordingCH().on("FROM loom.audit_log", [{"n": 0, "whole": 0, "whole_bytes": 0}])
    window = SimpleNamespace(since=datetime(2000, 1, 1), until=datetime(2000, 1, 2))
    await compliance.audit_estimate(ORG, "", {}, window, row_bytes=100, ch=ch)  # type: ignore[arg-type]
    [statement] = ch.statements("FROM loom.audit_log")
    assert {REMOVE, RETENTION, RULES, EXCLUDE} <= set(statement.params["cut"])
    assert {REMOVE, RETENTION, RULES, EXCLUDE} <= CUT_EVENTS


def test_a_user_export_never_matches_a_user_id_against_the_keyed_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `erasure.export` serves a user a source op's row because their user id,
    of hex characters alone, is part of the row's keyed hashes. A name the row holds
    elsewhere still matches."""
    _as(monkeypatch, "holds the removal")
    _names_none(monkeypatch, erasure_handlers)
    hashed = served_counts.label_hmac(ORG, REMOVE_NS, ENTRY)
    stored = {**EARLIER[REMOVE], "name": "zed-notes", "label_hmacs": [hashed]}
    row = _row(REMOVE, stored).model_dump()

    async def naming_rows(value: str) -> list[dict[str, object]]:
        return await erasure_handlers._naming(ORG, value, [], [row])

    assert asyncio.run(naming_rows(hashed[:6])) == []
    assert asyncio.run(naming_rows("zed")) == [row]

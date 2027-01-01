"""The counts of a source removal's, a retention change's and an exclusion rule's audit row,
in an org that may hold a labelled row, as `audit.list` and `erasure.export` serve them.

Each case writes the op's row in two worlds that differ only by one copy some reader is
not served, then reads it as one reader. The row records the counts whole, whoever sent the
op, and each reader is served them only where its labels hide no row they count: a reader
whose label scope keeps every row of the namespace and of its shadow, and reads every label
set the shadow held when the op counted, reads the counts of its world; any other reader
reads each count null beside `counts_withheld`, the same in both worlds.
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
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.erasure.app import handlers as erasure_handlers
from server.erasure.domain.failure_reason import caller_audit_subject
from server.insights.app import audit as audit_app
from server.insights.store.audit import AuditRow
from server.knowledge.api.models_sources import (
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRulesInput,
)
from server.knowledge.app import served_counts, source_controls, source_set_rules
from server.knowledge.domain.legal_holds import NO_COUNTS, AuditCounts
from tests.unit import test_source_counts_served as counts
from tests.unit import test_source_set_retention as retention
from tests.unit import test_source_set_rules as rules
from tests.unit.source_governance_fake import GovWorld
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS as REMOVE_NS
from tests.unit.test_knowledge_sources import ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_set_retention import World
from tests.unit.test_source_set_retention import world as world  # the fixture
from tests.unit.test_source_set_rules import w as w  # the fixture

REMOVE, RETENTION, RULES = (
    "knowledge.source.remove",
    "knowledge.source.set_retention",
    "knowledge.source.set_rules",
)
# The namespace each op's row is filed under.
NAMESPACES = {REMOVE: REMOVE_NS, RETENTION: retention.NS, RULES: "legal"}
# The keys each op's row records its counts under, and their values in each world: without
# the hidden copy, and with it.
COUNTED: dict[str, tuple[str, ...]] = {
    REMOVE: ("documents_pending", "documents_on_hold"),
    RETENTION: ("documents", "by_type"),
    RULES: ("matches", "documents"),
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
        # Reads every set the shadow holds now, which no longer holds the one the op
        # counted under: its copies went with the op.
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


def _as(monkeypatch: pytest.MonkeyPatch, reader: str | None, *, writing: bool = False) -> None:
    """The request's caller and its label scope, in an org that may hold a labelled row;
    None for a request with no caller, whose plain scope loads no set. `writing`: the
    caller of an op, who holds the role the op asks for, as the fixtures' request with no
    caller does, and is a caller only where the op decides whether it reads every copy
    (`served_counts.counts_whole`)."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        return LabelScope(targets=names) if reader is None else _scope(reader, names)

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    if not writing:
        monkeypatch.setattr(served_counts, "counts_whole", _COUNTS_WHOLE)
        monkeypatch.setattr(
            auth_context, "current_auth", lambda: None if reader is None else CALLER
        )
        return
    monkeypatch.setattr(auth_context, "current_auth", auth_context.current_auth_var.get)

    async def as_caller(org: str, namespace: str) -> bool:
        token = auth_context.current_auth_var.set(None if reader is None else CALLER)  # type: ignore[arg-type]
        try:
            return await _COUNTS_WHOLE(org, namespace)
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
    """The subject the op of `event` writes in one world."""
    if event == REMOVE:
        return _removal_row(request.getfixturevalue("fake"), monkeypatch, hidden)
    if event == RETENTION:
        return _retention_row(request.getfixturevalue("world"), hidden, dry_run=True)
    return _rules_row(request.getfixturevalue("w"), hidden)


# ---- how a reader reads them ----


def _row(event: str, subject: dict[str, Any]) -> AuditRow:
    return AuditRow(
        ts=datetime(2000, 1, 1, 12, 0, 0),
        event_type=event,
        org=ORG,
        namespace=NAMESPACES[event],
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
    monkeypatch: pytest.MonkeyPatch, event: str, subject: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """The row as `audit.list` answers the request's caller, its subject and hash, after
    checking that `erasure.export` answers the same subject."""
    _names_none(monkeypatch, audit_app)
    _names_none(monkeypatch, erasure_handlers)
    [listed] = asyncio.run(audit_app._answered(ORG, [_row(event, subject)], notes=False))
    _, [exported] = asyncio.run(
        erasure_handlers._as_answered(ORG, [], [_row(event, subject).model_dump()])
    )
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


@pytest.mark.parametrize("reader", ["whole", "removal", "shadow", "set gone"])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_source_rows_counts_go_only_to_a_reader_whose_labels_hide_none_they_count(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str, reader: str
) -> None:
    """Fails when the row of a source removal, a retention change or an exclusion rule,
    written in an org that may hold a labelled row by a caller who reads every copy,
    serves a reader who reads every copy it counts less than its counts, or serves any
    other reader a count, or a row that differs with a copy that reader is not served.
    A reader that reads every label set the shadow holds now, but not the one the op
    counted under, whose copies the op deleted, is such a reader."""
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


@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_a_request_with_no_caller_wrote_serves_its_counts_to_no_caller(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when the row of an op a request with no caller sent, whose scope loads no
    label set, serves its counts to a reader with a caller: it names no set that reader
    can be judged on. A request with no caller reads them."""
    _as(monkeypatch, None, writing=True)
    stored = _written(event, request, monkeypatch, True)
    _as(monkeypatch, "whole")
    _withheld(event, _read(monkeypatch, event, stored)[0])
    _as(monkeypatch, None)
    assert _counts(event, _read(monkeypatch, event, stored)[0]) == WHOLE[event][1]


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


# A row a build that records no label set wrote, in an org with no labelled row then: the
# counts of its answer.
EARLIER = {
    REMOVE: {"name": "s", "delete_documents": True, "documents_pending": 3, "documents_on_hold": 2},
    RETENTION: {"name": "s", "action": "preview", "documents": 3, "by_type": {"other": 3}},
    RULES: {"name": "s", "action": "preview", "matches": 3, "documents": 3},
}


@pytest.mark.parametrize("labelled", [False, True])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_row_an_earlier_build_wrote_serves_its_counts_only_where_no_row_is_labelled(
    monkeypatch: pytest.MonkeyPatch, event: str, labelled: bool
) -> None:
    """Fails when a row that names no label set, which a build that did not record them
    wrote, serves its counts to a reader in an org that may hold a labelled row, where no
    set it counted under can be judged, or withholds them in an org that holds none. A
    row that recorded a count null reads null."""
    _as(monkeypatch, "whole")

    async def possible(org: str) -> bool:
        return labelled

    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    served, _ = _read(monkeypatch, event, EARLIER[event])
    if labelled:
        _withheld(event, served)
    else:
        assert served == EARLIER[event]
    nulls = {**EARLIER[event], **dict.fromkeys(COUNTED[event])}
    assert _counts(event, _read(monkeypatch, event, nulls)[0]) == (None,) * len(COUNTED[event])


def test_a_removal_that_keeps_its_documents_is_served_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of a removal that keeps its documents, which counts nothing, is
    answered otherwise than as stored to a reader whose labels hide a row."""
    _as(monkeypatch, "removal")
    stored = {"org": ORG, "namespace": REMOVE_NS, "name": "s", "delete_documents": False}
    assert _read(monkeypatch, REMOVE, stored) == (stored, "a" * 64)


@pytest.mark.parametrize("stored", ["not json", "[3, 2]", '"s"'])
@pytest.mark.parametrize("event", [REMOVE, RETENTION, RULES])
def test_a_source_row_whose_subject_is_no_object_is_withheld_whole(event: str, stored: str) -> None:
    """Fails when a source op's row whose subject is no JSON object, which no builder
    writes, is served as stored to any reader: its counts cannot be told from the rest of
    it."""
    every = AuditCounts(documents=True, erasures=True, labels=None)
    for shown in (every, NO_COUNTS):
        served = caller_audit_subject(event, stored, org=ORG, hold_counts=shown)
        assert json.loads(served) == {"counts_withheld": True}


def test_a_label_state_past_the_bound_names_nothing_a_reader_can_be_judged_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose shadow holds more label sets than one row names has
    its row name some of them, which would serve the counts to a reader that reads those
    and not the rest: it names none, which serves them to no reader with a caller."""
    shadow = naming.shadow_of(REMOVE_NS)
    many = frozenset(range(1, served_counts.LABELS_RECORDED_MAX + 2))

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        return LabelScope(targets=names, shadows={shadow: tuple(many)}, loaded={shadow: many})

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(auth_context, "current_auth", lambda: CALLER)

    async def named() -> list[str] | None:
        assert await served_counts.counts_whole(ORG, REMOVE_NS)
        return served_counts.labels()

    assert asyncio.run(named()) is None

"""A source's governance counts, and whether a change of its retention or rules waits its
hour, against a document a caller is not served: a copy of the source stored in the
namespace with a removal entry the caller does not hold.

`knowledge.source.list` and `knowledge.source.inspect` answer what the source's last
governance pass counted (documents past retention, documents with no item time, held store
deletions), what each rule removed, kept out and could not check, each pending change's
count and types, the store check's counts and times, and on inspect its documents by their
turn maps' precision. Each counts every document, those a caller is not served included,
or moves with how many there are, so it goes only to a caller whose label scope keeps every
row of the namespace and of its shadow; any other caller, a namespace admin included, or
one whose scope cannot be read, gets none of them and `counts_withheld`, decided once
before any is read. A retention change, a rule change and a removal whose caller's scope
cannot be read answer as withheld too, and either change refuses the hash of a counted
preview.

Every reader of the namespace lists a pending change. So in an org that may hold a
labelled row, whether a change waits its hour is decided by its values alone, for a
caller who reads every copy too: a change that waited only when its plan found a document
would tell a reader whose labels hide that document that it exists.

Each case runs the same requests in two worlds that differ only by that document.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import time
import types
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.errors import PreconditionFailedError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import served_counts
from server.knowledge.app import source_governance as gov
from server.knowledge.app import sources as app
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain import sources as sources_domain
from server.knowledge.domain.source_controls import Change, decode_change
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import source_controls as controls_store
from server.observability import audit, degradations
from server.workers import pass_context
from tests.unit import test_source_set_retention as retention
from tests.unit import test_source_set_rules as rules
from tests.unit.source_governance_fake import GovWorld
from tests.unit.test_knowledge_sources import NS, ORG, _add, _done_check, _Governed, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_counts_served import _install, _removed, _rules_world
from tests.unit.test_source_set_retention import World
from tests.unit.test_source_set_retention import world as world  # the fixture
from tests.unit.test_source_set_rules import w as w  # the fixture

SOURCE = "design-decks"
AT = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)

# ---- knowledge.source.list and knowledge.source.inspect ----


def _recording(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> KnowledgeSource:
    """A Zoom recording source, whose transcripts get turn maps; inspect's list of its
    documents hides none."""

    async def none_hidden(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr(documents_repo, "label_hidden", none_hidden)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, SOURCE)
    src = fake.rows[key] = dataclasses.replace(
        fake.rows[key], kind="recording", config={"provider": "zoom"}
    )
    return src


def _counted_world(
    fake: _Store, governed: _Governed, src: KnowledgeSource, *, hidden: bool
) -> None:
    """A recording source that follows the store, with a 30-day retention, a title rule, a
    pending retention change, its governance row, a done store check, what its listing
    kept out and its transcripts by their turn maps. The hidden world counts one more
    document in each, the one the partial reader is not served, and its check ran a
    minute longer."""
    n = int(hidden)
    governed.controls_row(src, 30, follow_store=1)
    governed.pending(
        src,
        "pc_1",
        documents=3 + n,
        by_type=json.dumps({"meeting_transcript": 3 + n}),
        deletes_at=AT,
        created_at=AT,
        changed_at=AT,
    )
    if not governed.rules:  # once: its row holds when it was added
        governed.rule(src, "r_1", "salary")
    counts = {
        "retention_pending": 2 + n,
        "retention_pending_held": 1,
        "retention_unknown_time": 1 + n,
        "store_deleted_held": 4 + n,
    }
    governed.states[SOURCE] = (src.source_id, {"counts": counts, "rule_removed": {"r_1": 1 + n}})
    governed.checks[SOURCE] = _done_check(
        src,
        "sc_1",
        checked=5 + n,
        total=5 + n,
        missing_at_store=1 + n,
        started_at=AT - timedelta(hours=1),
        finished_at=AT + timedelta(minutes=n),
    )
    fake.turn_counts = {"turn": 2 + n, "marker": 0, "section": 0, "pending": 1}
    kept = {f"zoom://rec/{i}": "2026-03-01T00:00:00Z" for i in range(1 + n)}
    detail = {"status": "ok", "kept_out": {"r_1": kept}, "kept_unchecked": {"r_1": 1 + n}}
    fake.states[SOURCE] = {"state_value": "", "detail": json.dumps(detail)}


def _read(fake: _Store, governed: _Governed, held: list[bool]) -> dict[str, Any]:
    """The list entry and inspect answer as one caller reads them, the governance
    statements each sent, and whether the store figures were held back."""
    governed.sent.clear()
    held.clear()
    fake.turn_reads.clear()
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=SOURCE)
        )
    )
    return {
        "list": listed.sources[0].model_dump(mode="json"),
        "inspect": inspected.model_dump(mode="json"),
        "statements": [s for s, _ in governed.sent],
        "turn_reads": [r[0] for r in fake.turn_reads],
        "held_back": bool(held),
    }


def _differs(a: Any, b: Any, at: str = "") -> list[str]:
    """Where `a` and `b` differ, as dotted paths to each differing value."""
    if isinstance(a, dict) and isinstance(b, dict):
        return [
            p
            for k in sorted(a.keys() | b.keys())
            for p in _differs(a.get(k), b.get(k), f"{at}.{k}")
        ]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [
            p
            for i, (x, y) in enumerate(zip(a, b, strict=True))
            for p in _differs(x, y, f"{at}[{i}]")
        ]
    return [] if a == b else [f"{at}: {a!r} != {b!r}"]


@pytest.mark.parametrize("admin", [True, False])
def test_list_and_inspect_answer_a_partial_reader_no_governance_count(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """Fails when what list or inspect answers a caller whose labels hide a copy of the
    namespace differs with that copy: what the last governance pass counted, a pending
    change's count and types, a rule's tallies, what the rules kept out, the store check's
    counts and times, the turn map counts, the statements sent, or whether the store
    figures are shown."""
    _install(monkeypatch, partial=True)
    held: list[bool] = []
    monkeypatch.setattr(request_work, "withhold_store_parts", lambda: held.append(True))
    governed.admin = admin
    src = _recording(fake, monkeypatch)
    seen = []
    for hidden in (False, True):
        _counted_world(fake, governed, src, hidden=hidden)
        seen.append(_read(fake, governed, held))
    assert _differs(seen[0], seen[1]) == []
    assert seen[0]["held_back"]
    for entry in (seen[0]["list"], seen[0]["inspect"]):
        assert entry["counts_withheld"] is True
        assert (entry["retention_pending"], entry["retention_unknown_time"]) == (0, 0)
        assert entry["excluded_items"] == {}
        assert entry["rule_counts"] == {"title_contains": 1}  # rules, not documents
        [change] = entry["pending_changes"]
        assert (change["id"], change["documents"], change["by_type"]) == ("pc_1", None, None)
        assert entry["sync"].get("store_deleted_held") is None
        if admin:
            [rule] = entry["rules"]
            assert (rule["removed"], rule["excluded"], rule["unchecked"]) == (None, None, None)
            check = entry["store_check"]
            assert {k: check[k] for k in _CHECK_WITHHELD} == dict.fromkeys(_CHECK_WITHHELD)
            assert (check["check_id"], check["error"]) == ("sc_1", "")
    assert seen[0]["inspect"]["time_precision_counts"] == {}
    assert "counts" not in seen[0]["turn_reads"]  # the count is not read


# What a withheld caller reads as null of a store check.
_CHECK_WITHHELD = (
    "checked",
    "total",
    "missing_at_store",
    "started_at",
    "finished_at",
    "usable_until",
)


def test_list_and_inspect_answer_a_whole_reader_every_governance_count(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row is answered less than every document
    the counts take, or is told its counts were withheld."""
    _install(monkeypatch, partial=False)
    src = _recording(fake, monkeypatch)
    _counted_world(fake, governed, src, hidden=True)
    got = _read(fake, governed, [])
    for entry in (got["list"], got["inspect"]):
        assert "counts_withheld" not in entry
        assert (entry["retention_pending"], entry["retention_unknown_time"]) == (3, 2)
        assert entry["excluded_items"] == {"title_contains": 2}
        [change] = entry["pending_changes"]
        assert (change["documents"], change["by_type"]["meeting_transcript"]) == (4, 4)
        assert entry["sync"]["store_deleted_held"] == 5
        [rule] = entry["rules"]
        assert (rule["removed"], rule["excluded"], rule["unchecked"]) == (2, 2, 2)
        check = entry["store_check"]
        assert (check["checked"], check["total"], check["missing_at_store"]) == (6, 6, 2)
        assert check["finished_at"] == "2026-03-02T09:01:00Z" and check["usable_until"]
    assert got["inspect"]["time_precision_counts"] == {
        "turn": 3,
        "marker": 0,
        "section": 0,
        "pending": 1,
    }


def test_a_turn_mapped_source_with_no_governance_withholds_its_turn_times_alone(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when inspect counts a source's transcripts by their turn maps for a caller
    whose labels may hide one, where the source takes no retention: the decision is made
    for the turn times too."""
    _install(monkeypatch, partial=True)
    src = _recording(fake, monkeypatch)
    seen: list[dict[str, Any]] = []
    for hidden in (False, True):
        fake.turn_counts = {"turn": 2 + int(hidden), "marker": 0, "section": 0, "pending": 0}
        fake.turn_reads.clear()
        with monkeypatch.context() as m:
            m.setattr(sources_domain, "retention_governed", lambda _: False)
            out = asyncio.run(
                app.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=src.name)
                )
            )
        seen.append(
            {"inspect": out.model_dump(mode="json"), "reads": [r[0] for r in fake.turn_reads]}
        )
    assert _differs(seen[0], seen[1]) == []
    answer = seen[0]["inspect"]
    assert answer["time_precision_counts"] == {} and answer["counts_withheld"] is True
    assert seen[0]["reads"] == ["precisions"]


def test_list_and_inspect_hash_no_removal_entry(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list or inspect computes a keyed hash for a caller whose namespace lists
    a lapsed removal entry. Only a source op's audit row names those entries
    (`served_counts.labels`), and a read writes none, so hashing up to a thousand of them
    on each read is CPU spent for nothing."""
    _install(monkeypatch, partial=True)
    caller = types.SimpleNamespace(org=ORG, subject="")
    monkeypatch.setattr(
        served_counts, "auth_context", types.SimpleNamespace(current_auth=lambda: caller)
    )
    keyed: list[bytes] = []
    real = audit.keyed

    def counting(label: bytes, value: str) -> str:
        keyed.append(label)
        return real(label, value)

    monkeypatch.setattr(audit, "keyed", counting)
    src = _recording(fake, monkeypatch)
    _counted_world(fake, governed, src, hidden=True)
    got = _read(fake, governed, [])
    assert got["list"]["counts_withheld"] is True  # the entry was in the decision
    assert keyed == []


@pytest.mark.parametrize("partial", [True, False])
def test_an_unread_governance_view_says_whether_its_zeros_are_counts(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """Fails when a caller whose labels may hide a document reads the zeros of a source
    whose governance rows could not be read with no `counts_withheld`, or a caller who
    reads every row is told its counts were withheld."""
    _install(monkeypatch, partial=partial)
    src = _recording(fake, monkeypatch)
    _counted_world(fake, governed, src, hidden=False)
    governed.fail_reads = True
    got = _read(fake, governed, [])
    for entry in (got["list"], got["inspect"]):
        assert entry["retention_unreadable"] is True
        assert entry.get("counts_withheld") is (True if partial else None)


def test_an_unreadable_label_scope_withholds_the_counts_and_answers_the_read(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose label scope cannot be read is answered the counts over
    every document by list or inspect, or is refused the source read: the scope's failure
    withholds them, holds the store figures back and is named in `degraded`, once per
    request."""
    _install(monkeypatch, partial=False)
    held: list[bool] = []
    monkeypatch.setattr(request_work, "withhold_store_parts", lambda: held.append(True))
    src = _recording(fake, monkeypatch)
    _counted_world(fake, governed, src, hidden=True)
    loads: list[str] = []

    async def unread(org: str, namespaces: Any, *_: Any, **__: Any) -> Any:
        loads.append(org)
        raise RuntimeError("the label state did not answer")

    # The decision's scope alone: a hold's fill reads its own.
    monkeypatch.setattr(
        served_counts,
        "label_scope",
        types.SimpleNamespace(scope=unread, keeps_every_row=label_scope.keeps_every_row),
    )

    async def inspect_noted() -> tuple[Any, list[str]]:
        degradations.begin()
        out = await app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=src.name)
        )
        return out, degradations.current()

    out, noted = asyncio.run(inspect_noted())
    assert out.counts_withheld is True and held and len(loads) == 1
    assert (out.retention_pending, out.time_precision_counts) == (0, {})
    [note] = [n for n in noted if "label_scope_unread" in n]
    assert note.startswith("knowledge.source.inspect: label_scope_unread")

    async def list_noted() -> tuple[Any, list[str]]:
        degradations.begin()
        out = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        return out, degradations.current()

    held.clear()
    loads.clear()
    listed, noted = asyncio.run(list_noted())
    [entry] = listed.sources
    assert entry.counts_withheld is True and held and len(loads) == 1
    assert (entry.retention_pending, entry.excluded_items) == (0, {})
    [note] = [n for n in noted if "label_scope_unread" in n]
    assert note.startswith("knowledge.source.list: label_scope_unread")


# ---- a change and a removal whose caller's label scope cannot be read ----


def _scope_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on the counts decision's label scope does not answer; the org's label
    state and every read's own scope still do."""

    async def unread(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the label state did not answer")

    monkeypatch.setattr(
        served_counts,
        "label_scope",
        types.SimpleNamespace(
            scope=unread,
            keeps_every_row=label_scope.keeps_every_row,
            may_hold_labelled_rows=label_scope.may_hold_labelled_rows,
        ),
    )


def _noted(call: Callable[[], Any]) -> tuple[Any, list[str]]:
    """`call`'s answer, or its refusal, and the notes its request named in `degraded`."""

    def run() -> tuple[Any, list[str]]:
        degradations.begin()
        try:
            out = call()
        except PreconditionFailedError as e:
            out = e
        return out, degradations.current()

    return contextvars.copy_context().run(run)


def _unread_noted(op: str, noted: list[str]) -> bool:
    return any(n.startswith(f"{op}: label_scope_unread") for n in noted)


def test_an_unreadable_label_scope_withholds_a_retention_changes_counts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retention change whose caller's label scope cannot be read answers
    counts over every document, or confirms with the hash of a counted preview: its dry
    run and its confirm answer as withheld and name the failure in `degraded`, and the
    hash a whole read answered is stale."""
    op = "knowledge.source.set_retention"
    _install(monkeypatch, partial=False)
    retention._transcripts(world, 40, 31, 2)
    counted = retention.call(retention_days=30, dry_run=True).would_delete
    assert counted.counts_withheld is False and counted.documents == 2
    _scope_unread(monkeypatch)
    dry, noted = _noted(lambda: retention.call(retention_days=30, dry_run=True))
    assert dry.would_delete.counts_withheld is True and dry.would_delete.documents is None
    assert _unread_noted(op, noted)
    stale, noted = _noted(
        lambda: retention.call(
            retention_days=30, confirm=retention.NAME, preview_sha256=counted.preview_sha256
        )
    )
    assert isinstance(stale, PreconditionFailedError)
    assert stale.extra["reason"] == "preview_stale" and _unread_noted(op, noted)
    digest = dry.would_delete.preview_sha256
    done, noted = _noted(
        lambda: retention.call(retention_days=30, confirm=retention.NAME, preview_sha256=digest)
    )
    change = done.pending_change
    assert change is not None and (change.documents, change.by_type) == (None, None)
    assert _unread_noted(op, noted)


def test_an_unreadable_label_scope_withholds_a_rules_counts(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule change whose caller's label scope cannot be read answers counts
    or samples over every stored item, or confirms with the hash of a counted preview:
    its dry run and its confirm answer as withheld and name the failure in `degraded`,
    and the hash a whole read answered is stale."""
    op = "knowledge.source.set_rules"
    _install(monkeypatch, partial=False)
    _rules_world(w, hidden=False)
    rule = rules._title("salary")
    counted = rules.call(add=[rule], dry_run=True).would_delete
    assert counted.counts_withheld is False and counted.documents == 2
    _scope_unread(monkeypatch)
    dry, noted = _noted(lambda: rules.call(add=[rule], dry_run=True))
    assert dry.would_delete.counts_withheld is True and dry.would_delete.documents is None
    assert dry.previews[0].matches is None and _unread_noted(op, noted)
    stale, noted = _noted(
        lambda: rules.call(add=[rule], confirm=rules.NAME, preview_sha256=counted.preview_sha256)
    )
    assert isinstance(stale, PreconditionFailedError)
    assert stale.extra["reason"] == "preview_stale" and _unread_noted(op, noted)
    digest = dry.would_delete.preview_sha256
    done, noted = _noted(lambda: rules.call(add=[rule], confirm=rules.NAME, preview_sha256=digest))
    [change] = done.pending_changes
    assert (change.documents, change.by_type) == (None, None)
    assert _unread_noted(op, noted)


def test_an_unreadable_label_scope_withholds_a_removals_counts(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source removal whose caller's label scope cannot be read answers what
    is left of every copy, or is refused: it removes the source, answers as withheld and
    names the failure in `degraded`."""
    _install(monkeypatch, partial=False)
    _scope_unread(monkeypatch)
    got, noted = _noted(lambda: _removed(fake, monkeypatch, hidden=True)["answer"])
    assert got["documents_withheld"] is True
    assert (got["documents_pending"], got["documents_on_hold"]) == (None, None)
    assert _unread_noted("knowledge.source.remove", noted)


# ---- whether a change waits its hour ----


def _observed(world: World) -> dict[str, Any]:
    """What a partial reader is answered about the source's retention, and the statements
    it sent: a save of the values in force, and the refusal or answer of a shorter
    retention's dry run."""
    sent = len(world.statements)
    out: dict[str, Any] = {"unchanged": retention.call(retention_days=0).model_dump()}
    try:
        out["shorter"] = retention.call(retention_days=20, dry_run=True).model_dump()
    except PreconditionFailedError as e:
        out["shorter"] = dict(e.extra)
    out["statements"] = world.statements[sent:]
    return out


def test_a_whole_readers_retention_change_waits_its_hour_whatever_it_finds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in an org that may hold a labelled row, whether a retention change of a
    caller who reads every copy waits its hour depends on what its plan found: a change
    that found only a document another reader is not served would wait, one that found
    none would be in force at once, and that reader would tell the two apart."""
    seen, mine = [], []
    for hidden in (False, True):
        world.controls.clear()
        world.changes.clear()
        world.change_no = 0
        _install(monkeypatch, partial=False)
        retention._transcripts(world, 2, *((45,) if hidden else ()))
        mine.append(retention._confirmed(world))
        _install(monkeypatch, partial=True)
        seen.append(_observed(world))
    assert _differs(seen[0], seen[1]) == []
    assert all(m.pending_change is not None and m.retention_days == 0 for m in mine)
    assert seen[0]["shorter"]["reason"] == "change_pending"
    assert seen[0]["unchanged"]["pending_change"]["documents"] is None


def test_in_an_org_with_no_labelled_row_a_change_that_finds_nothing_is_in_force_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retention change that deletes nothing waits its hour where no reader
    is hidden a row: there its plan may decide."""
    _install(monkeypatch, partial=False, labelled=False)
    retention._transcripts(world, 2)
    out = retention._confirmed(world)
    assert out.pending_change is None and out.retention_days == 30


def test_a_whole_readers_change_that_may_not_delete_is_in_force_at_once_in_a_labelled_org(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in an org that may hold a labelled row, a change that its values say
    reaches nothing the retention in force keeps (a longer retention, or none) waits its
    hour."""
    _install(monkeypatch, partial=False, labelled=False)
    retention._transcripts(world, 2)
    assert retention._confirmed(world).retention_days == 30
    _install(monkeypatch, partial=False)
    retention._transcripts(world, 2, 45, 100)
    for days in (90, 0):
        out = retention.call(retention_days=days)
        assert out.changed and out.retention_days == days and out.pending_change is None


def test_a_whole_readers_follow_the_store_waits_its_hour_whatever_the_check_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in an org that may hold a labelled row, turning follow-the-store on as a
    caller who reads every copy is on at once when the check found no live copy and waits
    its hour when it found one another reader is not served."""
    seen, mine = [], []
    for hidden in (False, True):
        world.controls.clear()
        world.changes.clear()
        world.store.clear()
        world.change_no = 0
        _install(monkeypatch, partial=False)
        world.done_check(*(("zoom://rec/1",) if hidden else ()))
        mine.append(retention._follow_confirmed(world))
        _install(monkeypatch, partial=True)
        seen.append(_observed(world))
    assert _differs(seen[0], seen[1]) == []
    assert all(m.pending_change is not None and not m.follow_store for m in mine)
    assert seen[0]["shorter"]["reason"] == "change_pending"


def _added(rule: dict[str, Any]) -> Any:
    """`rule` added as a client does: confirmed when its dry run says it deletes."""
    would = rules.call(add=[rule], dry_run=True).would_delete
    if would is None:
        return rules.call(add=[rule])
    return rules.call(add=[rule], confirm=rules.NAME, preview_sha256=would.preview_sha256)


def test_a_whole_readers_rule_waits_its_hour_whatever_it_matches(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in an org that may hold a labelled row, whether a rule a caller who
    reads every copy adds waits its hour depends on what it matched: a rule that matched
    only a copy another reader is not served would wait, one that matched none would be
    swept at once, and that reader would tell the two apart by its pending change."""
    seen, mine = [], []
    for hidden in (False, True):
        w.rules.clear()
        w.changes.clear()
        _install(monkeypatch, partial=False)
        _rules_world(w, hidden=hidden)
        mine.append(_added(rules._title("hidden")))
        _install(monkeypatch, partial=True)
        sent = len(w.sent)
        answer = rules.call(add=[rules._title("budget")], dry_run=True).model_dump()
        seen.append({"answer": answer, "statements": [s for s, _ in w.sent[sent:]]})
    assert _differs(seen[0], seen[1]) == []
    assert all(len(m.pending_changes) == 1 for m in mine)
    [rule] = seen[0]["answer"]["rules"]
    assert rule["pending_change"] and rule["removed"] is None


# ---- a change that found nothing, at its hour ----


def _governance_pass() -> None:
    """One pass of the governance worker's per-source legs."""
    pass_context.begin(gov.WORKER)
    try:
        asyncio.run(gov.run_once(stop_at=time.monotonic() + 300, reads=gov.PassReads()))
    finally:
        pass_context.clear()


def _due(w: GovWorld, change_id: str) -> None:
    """The clock past `change_id`'s hour."""
    [row] = [r for r in w.changes if r["change_id"] == change_id]
    w.now = decode_change(row).deletes_at + timedelta(minutes=1)


def test_a_retention_change_that_found_nothing_deletes_what_is_past_retention_at_its_hour(
    w: GovWorld,
) -> None:
    """Fails when a pending retention change that counted no document when it was
    confirmed deletes nothing at its hour: the pass applies its values, so what is past
    the retention by then goes, whatever the change counted."""
    src = w.source("board-calls")
    found_nothing = Change(
        change_id="pc_1",
        source_id=src.source_id,
        cause="retention",
        rule_id="",
        state="pending",
        deletes_at=w.now + timedelta(hours=1),
        documents=0,
        by_type=controls_domain.by_type_of([]),
        previous={"retention_days": 0, "retention_scope": "all"},
        next={"retention_days": 30, "retention_scope": "all"},
        confirmed_by="human:ana@acme.com",
        created_at=w.now,
        changed_at=w.now,
    )
    w.changes.append(controls_store.change_row(src, found_nothing, version=1))
    _governance_pass()
    assert w.change_state("pc_1") == "pending" and w.removals == []
    w.doc(src, "zoom://young", 10)
    _due(w, "pc_1")
    w.docs_of(src, 2, days_old=40)  # past 30 days by its hour
    _governance_pass()
    assert w.change_state("pc_1") == "applied"
    assert w.controls_of(src).retention_days == 30
    assert w.live(src) == ["zoom://young"] and len(w.removed()) == 2


def test_a_rule_change_that_matched_nothing_deletes_what_it_matches_at_its_hour(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule added in an org that may hold a labelled row, which matched no
    stored copy and so waits its hour with a count of none, sweeps nothing at its hour:
    what it matches by then, a copy a turn wrote since included, goes."""
    _install(monkeypatch, partial=False)
    _rules_world(w, hidden=False)
    [src] = w.sources
    added = _added(rules._title("budget"))
    [change] = added.pending_changes
    assert change.documents == 0 and len(w.live(src)) == 3
    _governance_pass()
    assert w.removals == []  # before its hour
    w.doc(src, "https://drive/7", 3, item_type="other_document", title="Budget 2027")
    _due(w, change.id)
    _governance_pass()
    assert w.change_state(change.id) == "applied"
    assert w.removed() == ["https://drive/7"]
    assert "https://drive/7" not in w.live(src) and len(w.live(src)) == 3

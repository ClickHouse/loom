"""A source's governance counts, and whether a change of its retention or rules waits its
hour, against a document a caller is not served: a copy of the source stored in the
namespace with a removal entry the caller does not hold.

`knowledge.source.list` and `knowledge.source.inspect` answer what the source's last
governance pass counted (documents past retention, documents with no item time, held store
deletions), what each rule removed, kept out and could not check, each pending change's
count and types, and the store check's counts. Each counts every document, those a caller
is not served included, so it goes only to a caller whose label scope keeps every row of
the namespace and of its shadow; any other caller, a namespace admin included, gets none of
them and `counts_withheld`, decided before any is read.

Every reader of the namespace lists a pending change. So in an org that may hold a
labelled row, whether a change waits its hour is decided by its values alone, for a
caller who reads every copy too: a change that waited only when its plan found a document
would tell a reader whose labels hide that document that it exists.

Each case runs the same requests in two worlds that differ only by that document.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import request_work
from server.core.errors import PreconditionFailedError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_repo
from tests.unit import test_source_set_retention as retention
from tests.unit import test_source_set_rules as rules
from tests.unit.source_governance_fake import GovWorld
from tests.unit.test_knowledge_sources import NS, ORG, _add, _done_check, _Governed, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_counts_served import _install, _rules_world
from tests.unit.test_source_set_retention import World
from tests.unit.test_source_set_retention import world as world  # the fixture
from tests.unit.test_source_set_rules import w as w  # the fixture

SOURCE = "design-decks"
AT = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)

# ---- knowledge.source.list and knowledge.source.inspect ----


def _recording(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> KnowledgeSource:
    """A recording source; inspect's list of its documents hides none."""

    async def none_hidden(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr(documents_repo, "label_hidden", none_hidden)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, SOURCE)
    src = fake.rows[key] = dataclasses.replace(fake.rows[key], kind="recording")
    return src


def _counted_world(
    fake: _Store, governed: _Governed, src: KnowledgeSource, *, hidden: bool
) -> None:
    """A recording source that follows the store, with a 30-day retention, a title rule, a
    pending retention change, its governance row, a done store check and what its listing
    kept out. The hidden world counts one more document in each: the one the partial
    reader is not served."""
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
        src, "sc_1", checked=5 + n, total=5 + n, missing_at_store=1 + n, finished_at=AT
    )
    kept = {f"zoom://rec/{i}": "2026-03-01T00:00:00Z" for i in range(1 + n)}
    detail = {"status": "ok", "kept_out": {"r_1": kept}, "kept_unchecked": {"r_1": 1 + n}}
    fake.states[SOURCE] = {"state_value": "", "detail": json.dumps(detail)}


def _read(governed: _Governed, held: list[bool]) -> dict[str, Any]:
    """The list entry and inspect answer as one caller reads them, the governance
    statements each sent, and whether the store figures were held back."""
    governed.sent.clear()
    held.clear()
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
    counts, the statements sent, or whether the store figures are shown."""
    _install(monkeypatch, partial=True)
    held: list[bool] = []
    monkeypatch.setattr(request_work, "withhold_store_parts", lambda: held.append(True))
    governed.admin = admin
    src = _recording(fake, monkeypatch)
    seen = []
    for hidden in (False, True):
        _counted_world(fake, governed, src, hidden=hidden)
        seen.append(_read(governed, held))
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
            assert (check["checked"], check["total"], check["missing_at_store"]) == (
                None,
                None,
                None,
            )
            assert check["check_id"] == "sc_1"


def test_list_and_inspect_answer_a_whole_reader_every_governance_count(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row is answered less than every document
    the counts take, or is told its counts were withheld."""
    _install(monkeypatch, partial=False)
    src = _recording(fake, monkeypatch)
    _counted_world(fake, governed, src, hidden=True)
    got = _read(governed, [])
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

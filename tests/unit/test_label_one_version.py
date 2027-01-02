"""A memory key has one current version across a namespace and its derived shadow: a keyed
write compares against the version its caller is served, stores its row, and tombstones
the version under the other name; a version the caller is not served answers as no version.
The rows live in the in-process loom.memory (`tests.unit.memory_store`), read back after
each call, under a label scope that serves or hides the shadow's label set."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException

from server.core import governance_journal, label_scope, naming, request_work
from server.core.errors import GovernanceOutboxUnavailable
from server.core.per_item_scope import Rows
from server.memory import store as mr
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryGetByIdInput,
    MemorySetInput,
    MemoryUnpinInput,
    MemoryUpdateByIdInput,
)
from server.memory.app import after_write, labels, write
from server.memory.app import handlers as mem
from server.memory.app import update as update_mod
from server.memory.domain.labels import SUPERSEDED_TRACE, LabelSet
from tests.unit.memory_store import MemoryStore, read_both_names, wire_memory_store

ORG, NS, SHADOW, KEY = "acme", "c", "c~derived", "k"
# How a refusal of a kind's row stored apart says to save the text instead.
_NO_KIND = (
    "under a type of no kind and without the `decision` tag, at a key that holds no such row."
)
# What a refusal of a held restatement of a kind's row stored apart says to do: it keeps
# the held row's type whatever type it sends, and every write of the key served that row
# joins its label.
_HELD_APART_REMEDY = (
    "so save the content with memory.set under a type of no kind and without the "
    "`decision` tag at another key, one that holds no such row."
)
# What a refusal of a move of a row stored apart over a kind's row says to do: the move
# keeps that row's label whatever the call reads.
_MOVE_ELSEWHERE = (
    "Nothing was written. The row you move is stored apart under its own label, which a "
    "move keeps whatever the call reads, so move it to another key, one that holds no such "
    "row."
)
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
LABELLED = LabelSet(("r1#0",), (), "bot", "agent")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def stored(*_a: Any, **_kw: Any) -> None:
        return None

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's label sets carry no item

    monkeypatch.setattr(write.labels, "record_write", stored)
    monkeypatch.setattr(write.labels, "items_of_set", no_items)
    return store


def _scope(monkeypatch: pytest.MonkeyPatch, *, served: bool) -> None:
    """The request reads the target, and the shadow's label set when `served`; the shadows
    it lets in are noted on the running read, as the server's loader notes them."""
    shadows = {SHADOW: (LABELLED.label_set_id,)} if served else {}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)


def _body(
    value: Any, *, key: str = KEY, label: LabelSet | None = None, **fields: Any
) -> MemorySetInput:
    body = MemorySetInput(
        org=ORG, namespace=NS, memory_key=key, value=value, classify=False, **WHO, **fields
    )
    body._label = label
    return body


def _procedure(*steps: str, label: LabelSet | None = None) -> MemorySetInput:
    value = {"situation": "a deploy fails", "steps": list(steps)}
    return _body(value, label=label, memory_type="procedural")


def _retired(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What is retired with a tombstoned version, as (what, namespace): its vectors, its
    procedure's run ledger and the summaries that cite its key."""
    retired: list[tuple[str, str]] = []

    def recorder(what: str, answer: Any = None) -> Any:
        async def record(org: str, namespace: str, *_a: Any, **_kw: Any) -> Any:
            retired.append((what, namespace))
            return answer

        return record

    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", recorder("vectors"))
    monkeypatch.setattr(mr, "delete_procedure_runs_by_key", recorder("procedure_runs"))
    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", recorder("summaries", (0, 0)))
    return retired


def _live(store: MemoryStore, key: str = KEY) -> dict[str, dict[str, Any]]:
    """The key's live head under each name."""
    return {
        r["namespace"]: r
        for r in store.final().values()
        if r["memory_key"] == key and r["tombstoned_at"] is None
    }


def _reply(out: Any, *drop: str) -> dict[str, Any]:
    return out.model_dump(exclude={"version", "memory_id", "memory_key", *drop})


async def test_a_labelled_set_over_the_target_version_tombstones_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled write leaves the target's version live beside the row it
    stores in the shadow, or tombstones it announced as a delete."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("plain"))
    target = _live(store)[NS]
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    live = _live(store)
    assert list(live) == [SHADOW]
    assert live[SHADOW]["label_set_id"] == LABELLED.label_set_id
    (tomb,) = [r for r in store.history(str(target["memory_id"])) if r["tombstoned_at"]]
    assert (tomb["namespace"], tomb["source_trace"]) == (NS, SUPERSEDED_TRACE)


async def test_a_labelled_revision_keeps_what_follows_the_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the version a labelled revision supersedes under the other name is
    retired as a delete: its procedure's run ledger cleared, or the summaries that cite
    the key downgraded, though the key lives on in the shadow. Its vectors go."""
    _scope(monkeypatch, served=True)
    retired = _retired(monkeypatch)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner"))
    await mem.handle_memory_set(_procedure("check the logs", "check the metrics", label=LABELLED))
    assert {ns: r["memory_type"] for ns, r in _live(store).items()} == {SHADOW: "procedural"}
    assert retired == [("vectors", NS)]


async def test_a_delete_retires_what_follows_the_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control of the case above: a delete of the key, served under the shadow, takes
    the run ledger, kept under the key's target, and the summaries with it (the store reads
    those under both names); the vectors are the shadow row's own."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner"))
    await mem.handle_memory_set(_procedure("check the logs", "check the metrics", label=LABELLED))
    retired = _retired(monkeypatch)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True and _live(store) == {}
    assert sorted(retired) == [
        ("procedure_runs", NS),
        ("summaries", SHADOW),
        ("vectors", SHADOW),
    ]


X = "x@example.com"
# x's kept label: an item and x's kept entry.
KEPT = LabelSet(("r1#0", label_scope.kept_entry(X)), (), "person", "person")


def _kept_scope(monkeypatch: pytest.MonkeyPatch, label: LabelSet = KEPT) -> None:
    """The request reads as x, and reads x's kept label set `label`, which the shadow
    holds."""
    kept = label.label_set_id
    shadows = {SHADOW: (kept,)}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(
            targets=targets, shadows=shadows, kept={SHADOW: frozenset({kept})}
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))


@pytest.mark.parametrize("beside", [True, False])
async def test_a_kept_delete_beside_the_shared_version_keeps_what_follows_the_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """Fails when x's delete of their kept procedure, beside the shared version every other
    reader reads, clears the key's run ledger or judges the summaries that cite the key:
    the shared version they rest on is unchanged. Only the kept version's vectors go. With
    no other version left, the ledger and the summaries go with it, as for any delete."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner"))
    shared = _live(store)[NS]
    kept = {
        **shared,
        "namespace": SHADOW,
        "version": int(shared["version"]) + 1,
        "label_set_id": KEPT.label_set_id,
        "input_namespaces": list(KEPT.entries),
    }
    store.insert("loom.memory", [kept])
    if not beside:
        gone = datetime(2030, 1, 1, tzinfo=UTC)
        store.insert("loom.memory", [{**shared, "version": kept["version"], "tombstoned_at": gone}])
    _kept_scope(monkeypatch)
    retired = _retired(monkeypatch)

    async def live_keys(org: str, namespace: str, keys: list[str], **_kw: Any) -> set[str]:
        return {k for k in keys if _live(store, k)}

    monkeypatch.setattr(mr, "live_source_keys", live_keys)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True
    if beside:
        assert {ns: r["version"] for ns, r in _live(store).items()} == {NS: shared["version"]}
        assert retired == [("vectors", SHADOW)]
        assert (out.dependents_tombstoned, out.dependents_downgraded) == (0, 0)
    else:
        assert _live(store) == {}
        assert sorted(retired) == [
            ("procedure_runs", NS),
            ("summaries", SHADOW),
            ("vectors", SHADOW),
        ]


def _row(namespace: str, memory_type: str = "semantic", **cols: Any) -> mr.MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "org": ORG,
        "namespace": namespace,
        "memory_key": KEY,
        "memory_type": memory_type,
        "value": "text",
        "confidence": 1.0,
        "version": 7,
        "pinned": False,
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "expires_at": None,
        **WHO,
    }
    return mr.MemoryRow(**(fields | cols))


async def test_a_delete_judges_the_summaries_once_the_key_is_gone_under_both_names(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete judges the summaries that cite the key while a version of it
    the caller is not served is still live, judges them more than once, or counts those
    the caller cannot read: its reply's counts would then depend on rows it cannot read."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    hidden = _live(store)[SHADOW]
    served = {
        **hidden,
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "namespace": NS,
        "version": int(hidden["version"]) + 1,
        "label_set_id": 0,
        "reach_removed": [],
        "input_namespaces": [],
    }
    store.insert("loom.memory", [served])
    _scope(monkeypatch, served=False)
    _retired(monkeypatch)
    judged: list[tuple[str, list[str], Any]] = []

    async def downgrade(org: str, namespace: str, key: str, **kw: Any) -> tuple[int, int]:
        judged.append((namespace, sorted(_live(store)), kw["served"]))
        return 2, 3

    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", downgrade)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert (out.tombstoned, out.dependents_tombstoned, out.dependents_downgraded) == (True, 2, 3)
    [(namespace, live, admits)] = judged
    assert (namespace, live) == (NS, [])
    # The summaries are counted by what the caller reads: the target's rows, and not
    # the shadow's label set it is not served.
    assert admits(served) and not admits(hidden)


async def test_a_kind_record_goes_under_the_target_with_a_row_deleted_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kind row stored in the shadow, by a previous build's record op or by
    namespace.restore, has its key's records under the target, where every record op
    writes them. Fails when they are retired under the shadow's name, which holds none:
    the records would keep serving the deleted text under the target."""
    from server.core import pg

    asked: list[str] = []

    async def kind_records(org: str, namespace: str, keys: list[str], **_kw: Any) -> None:
        asked.append(namespace)

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return (0, 0)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(mem, "get_client", lambda: None)
    monkeypatch.setattr(mem, "_retire_searched", nothing)
    monkeypatch.setattr(mr, "tombstone_kind_records", kind_records)
    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", nothing)
    await mem._retire_derived(_row(SHADOW, "requirement"), version=8, op="memory.delete")
    assert asked == [NS]


async def test_a_wide_delete_removes_the_other_name_version_of_the_served_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the versions a delete removes with the served one come from the wide
    read, which holds one head a name, maybe another identity's: the served identity's
    version under the other name stays live, and another identity's goes."""
    from server.memory.domain.labels import Pair

    served = _row(SHADOW, agent="b", label_set_id=LABELLED.label_set_id)
    theirs = _row(NS, agent="c", memory_id="22222222-2222-2222-2222-222222222222")
    ours = _row(NS, agent="b", memory_id="33333333-3333-3333-3333-333333333333")
    asked: list[str] = []
    gone: list[Any] = []

    async def key_pair(identity: Any, key: str, **_kw: Any) -> Pair[Any]:
        asked.append(identity.agent)
        if identity.agent == "a":
            return Pair(served=None, hidden=(), live=())
        if identity.agent == "*":
            return Pair(served=served, hidden=(), live=(served, theirs))
        return Pair(served=served, hidden=(), live=(served, ours))

    async def unannounced(rows: Any, **_kw: Any) -> list[Any]:
        gone.extend(rows)
        return list(rows)

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return (0, 0)

    @asynccontextmanager
    async def removal(*_a: Any, **_kw: Any) -> Any:
        yield

    async def announce(*_a: Any, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr(mem.labels, "key_pair", key_pair)
    monkeypatch.setattr(mem, "tombstone_unannounced", unannounced)
    monkeypatch.setattr(mem, "_write_tombstone_row", nothing)
    monkeypatch.setattr(mem, "_retire_followers", nothing)
    monkeypatch.setattr(mem, "_retire_summaries", nothing)
    monkeypatch.setattr(mem, "_removal", removal)
    monkeypatch.setattr(mem.webhooks, "announce", announce)
    monkeypatch.setattr(mem, "assert_own_row", lambda *_a, **_kw: None)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True
    assert asked == ["a", "*", "b"]
    assert gone == [ours]


async def test_a_plain_set_over_a_served_shadow_version_keeps_its_label(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unlabelled revision of a labelled value lands in the target, where a
    reader the label excludes would read text built from the labelled one."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    out = await mem.handle_memory_set(_body("revised"))
    live = _live(store)
    assert list(live) == [SHADOW]
    assert live[SHADOW]["value"] == '"revised"'
    assert live[SHADOW]["input_namespaces"] == list(LABELLED.entries)
    assert out._label is not None and out._label.entries == LABELLED.entries


async def test_a_set_over_a_hidden_version_answers_as_over_no_version(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write compares against, inherits from or names a version the caller
    is not served: its reply differs from a first write of another key, or the hidden
    version stays live beside the row it stored."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    over_hidden = await mem.handle_memory_set(_body("mine"))
    first = await mem.handle_memory_set(_body("mine", key="fresh"))
    assert _reply(over_hidden) == _reply(first)
    # The hidden version under the other name goes after the answer.
    await after_write.drain()
    assert after_write.pending() == 0
    live = _live(store)
    assert list(live) == [NS]
    assert live[NS]["label_set_id"] == 0 and live[NS]["input_namespaces"] == []


def _beside(store: MemoryStore, **cols: Any) -> dict[str, Any]:
    """A newer unlabelled version of the shadow head under the target, as a previous build's
    write leaves it beside a labelled one."""
    shadow = _live(store)[SHADOW]
    row = {
        **shadow,
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "namespace": NS,
        "version": int(shadow["version"]) + 1,
        "label_set_id": 0,
        "input_namespaces": [],
        **cols,
    }
    store.insert("loom.memory", [row])
    return row


@pytest.mark.parametrize("under_the_other_name", [False, True])
async def test_a_proposal_over_a_fact_its_caller_is_served_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, under_the_other_name: bool
) -> None:
    """Fails when a proposal lands over an accepted fact the caller is served in the
    shadow, where the namespace-wide fact read does not look: as the served version, or
    as an older version under the other name than a served proposal, which the write
    would tombstone. Either way the fact would be retired for an untested value. Over the
    served shadow version the proposal would store that version's label, apart from every
    reviewer of the target, and is refused `review_required` before the fact guard."""
    from server.core.errors import AuthInsufficientError

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("accepted", label=LABELLED))
    if under_the_other_name:
        _beside(store, status="proposed", requires_review=1, value='"on trial"')
        with pytest.raises(HTTPException) as refused:
            await mem.handle_memory_set(_body("untested", proposed=True))
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "KEY_HOLDS_FACT"
    else:
        with pytest.raises(AuthInsufficientError) as held:
            await mem.handle_memory_set(_body("untested", proposed=True))
        assert held.value.extra["reason"] == "review_required"
    assert _live(store)[SHADOW]["value"] == '"accepted"'


async def test_a_proposal_over_a_hidden_fact_leaves_it_and_answers_as_over_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a proposal tombstones an accepted fact under the other name that its
    caller is not served, or is refused or answered differently because of it."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("accepted", label=LABELLED))
    _scope(monkeypatch, served=False)
    over_hidden = await mem.handle_memory_set(_body("untested", proposed=True))
    first = await mem.handle_memory_set(_body("untested", key="fresh", proposed=True))
    assert _reply(over_hidden, "next") == _reply(first, "next")
    live = _live(store)
    assert (live[SHADOW]["status"], live[SHADOW]["value"]) == ("active", '"accepted"')
    assert live[NS]["status"] == "proposed"


async def test_a_proposal_stored_as_a_duplicate_leaves_a_hidden_fact(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a proposal the conflict check judges a duplicate, stored with that status
    rather than `proposed`, tombstones an accepted fact under the other name that its
    caller is not served."""
    from server.memory.app import conflicts as cf
    from server.memory.domain.conflicts import ConflictResult

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("accepted", label=LABELLED))
    _scope(monkeypatch, served=False)

    async def duplicate(**_kw: Any) -> ConflictResult:
        return ConflictResult(verdict="duplicate", peers=[], duplicate_of_id="m-canonical")

    monkeypatch.setattr(cf, "check_on_commit", duplicate)
    await mem.handle_memory_set(_body("untested", proposed=True))
    live = _live(store)
    assert live[NS]["status"] == "duplicate"
    assert (live[SHADOW]["status"], live[SHADOW]["value"]) == ("active", '"accepted"')


async def test_a_delete_of_a_hidden_only_key_answers_as_for_a_missing_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete over a key whose only version the caller is not served answers
    otherwise than over a key with none, or leaves that version live."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    hidden = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    missing = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key="never", **WHO)
    )
    assert hidden.model_dump(exclude={"version"}) == missing.model_dump(exclude={"version"})
    assert hidden.tombstoned is False
    assert _live(store) == {}


async def test_a_delete_of_a_hidden_only_key_records_what_a_missing_key_s_does(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete over a key whose only version the caller is not served leaves on
    the run's record of the reply's reads (`request_work.collect_served`) what a delete
    over a key with none does not. Its removal of that version runs apart from the request
    (`labels.remove_unserved`) and judges the summaries that cite the key under the
    target's label scope (`handlers._judge_unserved_summaries`), whose shadows that scope
    lets in are noted as a read under it notes them; the delete's own read of the key takes
    the same scope over either key. The caller reads another set of each target's shadow,
    so the record names the shadow of each namespace a scope was taken over, and a scope of
    another namespace taken only beside the hidden version would be noted."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    other = (LABELLED.label_set_id + 1,)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): other for t in targets or () if not naming.is_shadow(t)}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)

    async def recorded(key: str) -> request_work.Served:
        with request_work.collect_served() as served:
            await mem.handle_memory_delete(
                MemoryDeleteInput(org=ORG, namespace=NS, memory_key=key, **WHO)
            )
        return served

    hidden = await recorded(KEY)
    assert _live(store) == {}
    assert hidden == await recorded("never")
    assert hidden.admitted == {SHADOW: set(other)}


def _records(monkeypatch: pytest.MonkeyPatch) -> list[governance_journal.Change]:
    """The governance records the call writes, each before its removal's first write."""
    records: list[governance_journal.Change] = []

    async def record(changes: Any, **_kw: Any) -> list[str]:
        batch = [changes] if isinstance(changes, governance_journal.Change) else list(changes)
        records.extend(batch)
        return [c.record_id for c in batch]

    monkeypatch.setattr(governance_journal, "record", record)
    return records


async def test_a_delete_of_a_hidden_only_key_is_a_recorded_removal(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete removes a version the caller is not served outside a governance
    removal: no record names it, so a restore of the journal would bring it back, and the
    guard counts the procedure's run ledger delete as a bypass. The record is filed under
    the scope the key was looked up in: every agent and session of the caller's user."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner", label=LABELLED))
    hidden = _live(store)[SHADOW]
    _scope(monkeypatch, served=False)
    records = _records(monkeypatch)
    monkeypatch.setattr(governance_journal, "_census", frozenset({"loom.procedure_runs"}))
    monkeypatch.setattr(governance_journal, "_BYPASS", Counter())
    ledger: list[str] = []

    async def delete_runs(org: str, namespace: str, key: str) -> None:
        governance_journal.observe_statement("ALTER TABLE loom.procedure_runs DELETE WHERE 1")
        ledger.append(namespace)

    monkeypatch.setattr(mr, "delete_procedure_runs_by_key", delete_runs)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is False and _live(store) == {}
    assert ledger == [NS] and governance_journal.bypasses() == []
    [change] = records
    assert (change.kind, change.namespace) == ("memory.delete", NS)
    assert (change.agent, change.user_id, change.session_id) == ("*", "-", "*")
    assert change.body == {"ids": [str(hidden["memory_id"])]}


async def test_a_hidden_only_key_whose_removal_is_not_recorded_answers_as_missing(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refused governance record answers a 503 over a key whose only version
    the caller is not served: an absent key answers found=False, so the error would tell
    the caller a version exists. Nothing is removed."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)

    async def refused(*_a: Any, **_kw: Any) -> list[str]:
        raise GovernanceOutboxUnavailable()

    monkeypatch.setattr(governance_journal, "record", refused)
    hidden = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    missing = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key="never", **WHO)
    )
    assert hidden.model_dump(exclude={"version"}) == missing.model_dump(exclude={"version"})
    assert list(_live(store)) == [SHADOW]


async def test_a_delete_records_both_names_and_retires_the_key_once(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete over a key live under both names (a previous build's write
    beside a labelled one) files a record under the shadow, leaves the other version's id
    out of its records or names both in one record, which would stay for a version whose
    tombstone was refused, or deletes the key's run ledger once for each version."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner", label=LABELLED))
    shadow = _live(store)[SHADOW]
    plain = _beside(store)
    records = _records(monkeypatch)
    retired = _retired(monkeypatch)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True and _live(store) == {}
    assert [change.namespace for change in records] == [NS, NS]
    assert [change.body for change in records] == [
        {"ids": [plain["memory_id"]]},
        {"ids": [str(shadow["memory_id"])]},
    ]
    assert sorted(retired) == [
        ("procedure_runs", NS),
        ("summaries", NS),
        ("vectors", NS),
        ("vectors", SHADOW),
    ]


@pytest.mark.parametrize("served", [True, False])
async def test_a_delete_whose_other_name_tombstone_fails_still_judges_the_summaries(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when a failure to tombstone the version under the other name skips the
    summaries that cite the key, which a retry would not judge once only a hidden version
    is left, or reaches a caller not served that version, telling it the version exists.
    A version the caller is served stays and reads serve it next, so its failure is
    raised for the caller to delete again."""
    from server.core.errors import BackendUnavailableError

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _beside(store)
    _scope(monkeypatch, served=served)
    retired = _retired(monkeypatch)

    async def failed(*_a: Any, **_kw: Any) -> list[Any]:
        raise BackendUnavailableError("the store is down")

    monkeypatch.setattr(mem, "tombstone_unannounced", failed)
    delete = mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    if served:
        with pytest.raises(BackendUnavailableError):
            await delete
    else:
        assert (await delete).tombstoned is True
    assert ("summaries", NS) in retired
    assert list(_live(store)) == [SHADOW]


async def test_a_delete_of_a_served_shadow_version_tombstones_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert (out.tombstoned, out.found) == (True, True)
    assert _live(store) == {}


@pytest.mark.parametrize("served", [True, False])
async def test_unpin_acts_on_the_served_version_alone(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when unpin changes a version the caller is not served, or answers it."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_pin(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=served)
    out = await mem.handle_memory_unpin(
        MemoryUnpinInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    head = _live(store)[SHADOW]
    assert out.unpinned is served
    assert bool(head["pinned"]) is not served
    assert out.memory_id == (str(head["memory_id"]) if served else "")


async def test_under_postgres_a_set_is_held_to_the_head_it_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, the head a write is committed above is
    read through the label condition: a live target head carrying a removal the caller
    does not hold then reads as none, the commit's recheck finds it and refuses every
    round, and a set over it never lands where a set over a fresh key would."""
    from server.core import pg
    from server.memory.app import conflicts
    from server.memory.store.pg_memory import HeadMoved, write_recheck

    hidden = mr.MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org=ORG,
        namespace=NS,
        memory_key=KEY,
        memory_type="semantic",
        value="theirs",
        confidence=1.0,
        version=7,
        pinned=False,
        created_at=datetime(2030, 1, 1, tzinfo=UTC),
        expires_at=None,
        reach_removed=["r2#0"],
        **WHO,
    )

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: ("r2#0",)})

    async def heads(*_a: Any, include_tombstoned: bool = False, **_kw: Any) -> list[Any]:
        assert include_tombstoned  # a deleted head comes in the same read
        return [hidden]

    async def scoped(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the head is read once, with the pair, unscoped by label")

    async def no_holder(*_a: Any, **_kw: Any) -> None:
        return None  # no pinned row holds the key

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(mr, "live_heads_of_key", heads)
    monkeypatch.setattr(mr, "get_by_key", scoped)
    monkeypatch.setattr(conflicts, "start_write_config", lambda *_a: None)
    monkeypatch.setattr(write, "_key_holder", no_holder)
    _cfg, head, _holder, pair, label, _compared = await write._set_fetch_existing(
        _body("mine"), None
    )
    assert (pair.served, pair.hidden, label) == (None, (hidden,), None)
    assert head is hidden
    row = {"pinned": False, "version": hidden.version + 1, "content_sha256": "b" * 64}
    write_recheck(head, row)(vars(hidden))  # the commit finds the head it was held to
    with pytest.raises(HeadMoved):
        write_recheck(None, row)(vars(hidden))


async def _shown(call: Awaitable[Any]) -> Any:
    """A handler's reply as the transport presents it: each derived shadow the request
    was served from named as its target (`gates.handled`)."""
    with request_work.collect_served() as served:
        reply = await call
    return label_scope.present_answer(reply, served.admitted)


def _as_writer(actor: str) -> None:
    """The calls that follow in this test's task write as `actor`, the writer the
    own-writer clause admits (`label_scope.OWN_ACTOR_COLUMNS`)."""
    from server.memory.domain.provenance import pipeline_actor_var

    pipeline_actor_var.set(actor)  # the test's own task context, which no other test reads


@pytest.mark.parametrize("conditional", [False, True])
async def test_the_writer_of_a_row_it_no_longer_reads_revises_and_deletes_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, conditional: bool
) -> None:
    """Fails when the own-writer clause does not reach a revision or a delete: the writer
    whose reach no longer admits its labelled row could neither revise nor remove it; or
    when it reaches a read: the writer would still be served the row; or when the
    revision drops the label it replaced."""
    _as_writer("sa:x")
    _scope(monkeypatch, served=True)
    out = await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    by_id = await mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=out.memory_id))
    assert by_id.found is False
    revised = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=ORG,
            memory_id=out.memory_id,
            value="revised from r1",
            if_match_sha256=out.content_sha256 if conditional else "",
        )
    )
    assert revised.updated is True
    (head,) = _live(store).values()
    assert (head["namespace"], head["value"]) == (SHADOW, '"revised from r1"')
    assert head["input_namespaces"] == list(LABELLED.entries)
    deleted = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert (deleted.tombstoned, deleted.found) == (True, True)
    assert _live(store) == {}


async def test_another_writer_meets_a_hidden_row_as_a_random_id(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.get_by_id or memory.update_by_id over a row the caller is not
    served answers otherwise than over an id that names no row, or revises it."""
    _as_writer("sa:x")
    _scope(monkeypatch, served=True)
    out = await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _as_writer("sa:y")
    _scope(monkeypatch, served=False)
    random_id = "99999999-9999-9999-9999-999999999999"
    for memory_id in (out.memory_id, random_id):
        assert (
            await mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=memory_id))
        ).model_dump() == (
            await mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=random_id))
        ).model_dump()
    revised = [
        (
            await update_mod.handle_memory_update_by_id(
                MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="mine")
            )
        ).model_dump()
        for memory_id in (out.memory_id, random_id)
    ]
    assert revised[0] == revised[1] and revised[0]["updated"] is False
    assert _live(store)[SHADOW]["value"] == '"built from r1"'


async def test_a_reply_over_a_shadow_row_names_the_target(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.set or memory.get_by_id names the derived shadow a served row is
    stored under, once the transport presents its reply (`gates.handled`): the handler
    must note the shadow it served, so the reply names the target alone."""
    _scope(monkeypatch, served=True)
    out = await _shown(mem.handle_memory_set(_body("built from r1", label=LABELLED)))
    by_id = await _shown(
        mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=out.memory_id))
    )
    assert by_id.found and by_id.namespace == NS
    for reply in (out, by_id):
        assert naming.SHADOW_SUFFIX not in reply.model_dump_json()


async def test_under_postgres_a_set_holds_the_version_it_is_served_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the commit holds only the head under the name the write is stored in:
    a conditional write under the other name since passes its precondition on both sides,
    and if_match_sha256 no longer keeps the concurrent writer out."""
    from server.memory.app import set_commit
    from server.memory.store.pg_memory import HeadMoved
    from server.memory.store.rows import identity_key

    admissions: list[Any] = []

    async def commit(_rows: Any, *, admission: Any, **_kw: Any) -> None:
        admissions.append(admission)

    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    served = _row(NS, content_sha256="a" * 64)
    row = {**vars(_row(SHADOW)), "version": 8, "content_sha256": "b" * 64}
    w = set_commit._SetWrite(
        input=_body("mine", label=LABELLED, if_match_sha256="a" * 64),
        version=8,
        retyped_from="",
        existing=served,
        expires_at=None,
        head=None,  # no row under the shadow yet
        memory_row=row,
    )
    await set_commit.commit_set_rows(w, [row], 0)
    (admission,) = admissions
    assert admission.head_keys == (identity_key(served),)
    admission.recheck(identity_key(served), vars(served))  # unchanged: the write lands
    with pytest.raises(HeadMoved):
        admission.recheck(identity_key(served), {**vars(served), "version": 9})
    admission.recheck(identity_key(row), None)  # its own name still holds no row


@pytest.mark.parametrize(("served", "counted"), [(True, 1), (False, 0)])
async def test_a_delete_version_counts_only_the_summaries_its_caller_reads(
    monkeypatch: pytest.MonkeyPatch, served: bool, counted: int
) -> None:
    """Fails when memory.delete_version counts the summaries that cite the key in the
    derived shadow its caller is not served: its reply's counts would say they exist."""
    _scope(monkeypatch, served=served)
    summary = {"namespace": SHADOW, "label_set_id": LABELLED.label_set_id, "reach_removed": []}

    async def downgrade(org: str, namespace: str, key: str, **kw: Any) -> tuple[int, int]:
        kept = sum(1 for s in [summary] if kw["served"] is None or kw["served"](s))
        return kept, kept

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", downgrade)
    for name in ("_history_in_clickhouse", "_key_moved_on", "_retire_followers", "_close_check"):
        monkeypatch.setattr(mem, name, nothing)
    monkeypatch.setattr(mem.webhooks, "announce", nothing)
    monkeypatch.setattr(mem, "get_client", lambda: None)
    out = await mem.finish_delete_check(_row(NS), {"checked": 7, "tombstone": 8})
    assert out.tombstoned is True
    assert (out.dependents_tombstoned, out.dependents_downgraded) == (counted, counted)


async def test_a_hidden_only_key_whose_tombstone_fails_answers_as_missing(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a store error while the hidden version is tombstoned reaches the caller:
    an absent key answers found=False, so the error would tell the caller a version
    exists. The version stays for the next delete."""
    from server.core.errors import BackendUnavailableError

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)

    async def failed(*_a: Any, **_kw: Any) -> None:
        raise BackendUnavailableError("the store is down")

    monkeypatch.setattr(mem, "_write_tombstone_row", failed)
    hidden = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    missing = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key="never", **WHO)
    )
    assert hidden.model_dump(exclude={"version"}) == missing.model_dump(exclude={"version"})
    assert list(_live(store)) == [SHADOW]


async def test_a_hypothesis_set_over_a_hidden_one_is_heard_as_a_new_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the hypothesis status logic judges a write against the version under
    the name the row lands in that its caller is not served: the row's tags are the
    caller's own, not set against the evidence, so its status must be recomputed."""
    from server.memory.store import lifecycle

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("latency rises", label=LABELLED, memory_type="hypothesis"))
    _scope(monkeypatch, served=False)
    heard: list[tuple[str, list[str]]] = []

    async def hook(org: str, namespace: str, keys: list[str], **kw: Any) -> None:
        heard.append((namespace, list(kw["hypotheses"])))

    monkeypatch.setattr(lifecycle, "_experiment_hook", hook)
    await mem.handle_memory_set(_body("latency falls", label=LABELLED, memory_type="hypothesis"))
    assert (SHADOW, [KEY]) in heard


async def test_a_set_whose_union_widens_past_the_limit_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a keyed write stores the union of its own label and the served
    version's past the limit a computed label is refused at. A write that adds no
    namespace keeps the version's label."""
    from server.core.errors import LabelTooWideError
    from server.settings import settings

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    monkeypatch.setattr(settings, "write_label_max_namespaces", 1)
    wider = LabelSet(("r2#0",), (), "bot", "agent")
    with pytest.raises(LabelTooWideError) as refused:
        await mem.handle_memory_set(_body("built from r1 and r2", label=wider))
    assert refused.value.extra["namespaces"] == ["r1", "r2"]
    assert _live(store)[SHADOW]["value"] == '"built from r1"'
    await mem.handle_memory_set(_body("built from r1 again", label=LABELLED))
    assert _live(store)[SHADOW]["value"] == '"built from r1 again"'


def _kind_write_reads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The reads and checks a record op makes before its row, answered as for a first
    record with no edges, and its record write, whose inputs come back in the list."""
    from server.memory.api.models_kinds import KindState
    from server.memory.app import kind_records, records, upstream_settle

    written: list[Any] = []

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return None

    async def no_heads(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    async def checked(*_a: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    async def no_edges(*_a: Any, **kw: Any) -> Any:
        return upstream_settle.DependsOnCheck()

    async def write_record(input: Any, **_kw: Any) -> Any:
        written.append(input)
        stated = {
            "record_id": "r",
            "superseded_record_id": "",
            "_fields": {},
            "_prior_fields": None,
        }
        return type("Record", (), stated)()

    monkeypatch.setattr(kind_records, "require_kinds_open", nothing)
    monkeypatch.setattr(kind_records, "held_writer_heads", no_heads)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", nothing)
    monkeypatch.setattr(kind_records, "checked_text", checked)
    monkeypatch.setattr(upstream_settle, "check_edges", no_edges)
    monkeypatch.setattr(records, "write_record", write_record)
    monkeypatch.setattr(kind_records, "tombstone_kind_records", nothing)

    async def state(*_a: Any, **_kw: Any) -> KindState:
        return KindState(kind="requirement")

    monkeypatch.setattr(kind_records, "_written_state", state)
    return written


async def _in_shadow(value: Any, memory_type: str, *, key: str = KEY) -> None:
    """A row of `memory_type` stored in the shadow under `LABELLED` by an in-process write
    that sets no `_kind_row`, as a previous build or namespace.restore stored a kind's row
    there."""
    await mem.handle_memory_set(_body(value, key=key, label=LABELLED, memory_type=memory_type))


async def _labelled(*_a: Any) -> LabelSet:
    """The label a wire write computes: `LABELLED`."""
    return LABELLED


# What memory.set's restatement changes of the row it reinforces (memory.pin's pins it
# too), and what a move changes of the row it moves.
_RESTATED = {"version", "updated_at", "reinforcement_count", "last_reinforced_at", "mentioned_at"}
_MOVED = {"memory_id", "memory_key", "version", "created_at", "updated_at", "last_reinforced_at"}


def _changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {c for c in after if after[c] != before[c]}


def _batch_in(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """memory.bulk_set's batch path runs on the client `wire_memory_store` wired, as
    memory.set does; the usage events it records, as (namespace, memory id, event type),
    go on the list returned."""
    from server.core import ch
    from server.memory.app import bulk_set
    from server.memory.store import usage
    from tests.unit.memory_store import FixedEmbedder

    events: list[tuple[str, ...]] = []

    async def record(*, memory_id: str, namespace: str, event_type: str, **_: Any) -> None:
        events.append((namespace, memory_id, event_type))

    monkeypatch.setattr(bulk_set, "get_client", ch.get_client)
    monkeypatch.setattr(bulk_set, "get_embedder", lambda: FixedEmbedder())
    monkeypatch.setattr(usage, "record_usage_event", record)
    return events


async def test_a_decision_row_over_a_served_shadow_version_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision's record is stored in the namespace, and a redaction pairs it with the
    namespace's versions of the key, so `decision.record`'s row write
    (`set_decision_row`), served the key's labelled version, is refused 422
    `label_too_wide`, cause `record`, before anything is stored. Fails when the row takes
    the served version's label and lands in the shadow, apart from its record."""
    from server.core.errors import LabelTooWideError
    from server.memory.app import decision, kind_records

    _scope(monkeypatch, served=True)
    await _in_shadow("we chose the queue", "decision")
    before = list(store.versions)

    async def checked(*_a: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    monkeypatch.setattr(decision, "checked_text", checked)
    monkeypatch.setattr(kind_records, "checked_text", checked)
    with pytest.raises(LabelTooWideError) as refused:
        await decision.set_decision_row(
            org=ORG,
            namespace=NS,
            run_id="-",
            key=KEY,
            payload={
                "category": "storage",
                "scenario": "which store holds the sessions",
                "reasoning": "it fits the write rate",
                "outcome": "a key-value store",
                "alternatives": "one file per session",
            },
            tags=["decision"],
            valid_at=None,
            files=None,
            source_class=None,
            source_resource_id="",
            **WHO,
        )
    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
    assert store.versions == before


async def test_a_requirement_recorded_over_a_served_shadow_version_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`requirement.record` served the key's labelled version is refused 422
    `label_too_wide`, cause `record`, and stores neither the row nor its record; so is a
    pin of that version. A redaction of the version right before the head then purges no
    record. Fails when the row lands in the shadow and its record in the target: a pin
    then copies the record op's version, and the redaction of that version purges the
    record (1) while the live requirement still serves its text."""
    import json as _json

    from server.core.errors import LabelTooWideError
    from server.memory.api.models_kinds import RequirementRecordInput
    from server.memory.app import curation, kind_records
    from server.memory.domain.redaction_lineage import RecordStamp, Version
    from server.memory.store.history import HistoryTarget

    _scope(monkeypatch, served=True)
    await _in_shadow("Pages load in three seconds.", "requirement")
    await _in_shadow("Pages load in two seconds.", "requirement")
    before = list(store.versions)
    written = _kind_write_reads(monkeypatch)
    sent = RequirementRecordInput(
        org=ORG, namespace=NS, agent="a", memory_key=KEY, name="latency", statement="Pages load."
    )
    with pytest.raises(LabelTooWideError) as refused:
        await kind_records.handle_requirement_record(sent)
    assert refused.value.extra["cause"] == "record"
    assert (store.versions, written) == (before, [])
    head = _live(store)[SHADOW]
    monkeypatch.setattr(write, "_write_label", _labelled)
    with pytest.raises(LabelTooWideError):
        await mem.handle_memory_pin_op(_body(_json.loads(head["value"]), memory_type="requirement"))
    assert store.versions == before

    shadow = sorted(
        (r for r in store.versions if r["namespace"] == SHADOW and r["memory_key"] == KEY),
        key=lambda r: int(r["version"]),
    )
    named = shadow[-2]
    stamped = [
        RecordStamp("r", int(named["version"]) + 1, _json.dumps(_fields_of(w)), "requirement")
        for w in written
    ]

    async def kind_records_of(*_a: Any, **_kw: Any) -> list[RecordStamp]:
        return stamped

    async def versions_of(key: Any, _ids: Any) -> list[Version]:
        return [
            Version(int(r["version"]), str(r["content_sha256"]))
            for r in store.versions
            if r["namespace"] == key[1] and r["memory_key"] == KEY
        ]

    purged: list[Any] = []

    async def purge(*args: Any) -> None:
        purged.append(args)

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(mr, "kind_records", kind_records_of)
    monkeypatch.setattr(mr, "key_versions", versions_of)
    monkeypatch.setattr(mr, "purge_kind_records", purge)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    target = HistoryTarget.from_row({**named, "org": ORG})
    live = _live(store)[SHADOW]
    heads: dict[str, Any] = {SHADOW: _Head(str(live["memory_id"]), int(live["version"]))}
    count = await curation._purge_kind_records(ORG, target, [int(named["version"])], heads)
    assert (count, purged) == (0, [])


class _Head(NamedTuple):
    """A live head as the record purge reads it."""

    memory_id: str
    version: int


async def test_a_decision_set_under_a_label_stored_apart_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.set of a decision, or of a row tagged one, under a label that narrows its
    readers is refused 422 `label_too_wide`, cause `record`, with nothing stored, as a
    decision's record op is, saying to save it under a type of no kind and without the
    `decision` tag. The same label on a fact stores the row in the shadow. Fails when the
    decision row lands in the shadow."""
    from server.core.errors import LabelTooWideError

    _scope(monkeypatch, served=True)
    monkeypatch.setattr(write, "_write_label", _labelled)
    for sent in (
        _body("we chose the queue", memory_type="decision"),
        _body("we chose the queue", tags=["decision"]),
    ):
        with pytest.raises(LabelTooWideError) as refused:
            await write.handle_memory_set_op(sent)
        extra = refused.value.extra
        assert (extra["cause"], extra["namespaces"]) == ("record", ["r1"])
        # What to do: a type of no kind, and no `decision` tag, which a tagged fact carries.
        assert refused.value.message.endswith(_NO_KIND)
    assert store.versions == []
    await write.handle_memory_set_op(_body("the queue holds a day", memory_type="semantic"))
    assert list(_live(store)) == [SHADOW]


@pytest.mark.parametrize("kind", ["decision", "requirement", "hypothesis", "experiment"])
@pytest.mark.parametrize("op", ["set", "pin", "bulk_set", "move"])
async def test_a_held_restatement_of_a_kind_row_under_a_label_stored_apart_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """A person stands behind a decision, requirement, hypothesis or experiment stored in
    the namespace. An agent's restatement of it, sent as a fact (memory.set, memory.pin, a
    memory.bulk_set entry written alone, or memory.move of a labelled fact of the same
    text onto its key) under a label stored apart, would store it in the shadow and
    supersede the kind's row (`labels.retires_kind_row`): refused 422 `label_too_wide`,
    cause `record`, with nothing stored, before the guards that keep the held head's type.
    Its text says to write from a call that reads none of the label, or to save the
    content under a type of no kind at a key that holds no such row: memory.set and
    memory.pin then reinforce the held row in the namespace, and the bulk entry, which
    takes the batch's path, records the evidence of a restatement on it. For the move,
    whose source is stored apart under a label the move keeps whatever the call reads, it
    says to move the row to another key that holds no such row, which stores the row
    there in the shadow and leaves a redirect. Fails when the restatement is stored in the
    shadow under the kind's type, beside the person's version and apart from the
    namespace's record, when only a decision is refused, or when the text gives a remedy
    that is refused again."""
    from server.core.errors import LabelTooWideError
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.api.models_move import MemoryMoveInput
    from server.memory.app import bulk_labels
    from server.memory.app import move as move_mod
    from server.memory.store import protection_gate

    value = "we chose the queue"
    await mem.handle_memory_set(_body(value, memory_type=kind))
    _scope(monkeypatch, served=True)
    if op == "move":
        await _in_shadow(value, "semantic", key="moved")
        read_both_names(monkeypatch, store)
    before = list(store.versions)
    monkeypatch.setattr(write, "_write_label", _labelled)
    monkeypatch.setattr(protection_gate, "holds", lambda head: head.memory_key == KEY)
    if op == "bulk_set":

        async def entry_label(*_a: Any, **_kw: Any) -> LabelSet:
            return LABELLED

        monkeypatch.setattr(labels, "entry_label", entry_label)
        sent = MemoryBulkSetInput(
            org=ORG, namespace=NS, entries=[{"memory_key": KEY, "value": value}], **WHO
        )
        out = await bulk_labels.handle_memory_bulk_set_op(sent)
        (result,) = out.written
        assert result.conflict_verdict == "write_refused"
        assert result.next.startswith("VALIDATION_FAILED")
        assert result.next.endswith(_NO_KIND)
    else:
        with pytest.raises(LabelTooWideError) as refused:
            if op == "move":
                moved = MemoryMoveInput(
                    org=ORG, namespace=NS, agent="a", from_key="moved", to_key=KEY
                )
                await move_mod.handle_memory_move(moved)
            else:
                handler = write.handle_memory_set_op if op == "set" else mem.handle_memory_pin_op
                await handler(_body(value))
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
        message = refused.value.message
        assert "r1" in message
        assert message.endswith(_MOVE_ELSEWHERE if op == "move" else _NO_KIND)
    assert store.versions == before
    assert list(_live(store)) == [NS]
    # The way out the text gives.
    (held,) = _live(store).values()
    if op == "move":
        (source,) = _live(store, "moved").values()
        elsewhere = MemoryMoveInput(
            org=ORG, namespace=NS, agent="a", from_key="moved", to_key="elsewhere"
        )
        out = await move_mod.handle_memory_move(elsewhere)
        (dest,) = _live(store, "elsewhere").values()
        assert (dest["namespace"], dest["memory_id"]) == (SHADOW, out.memory_id)
        assert _changed(source, dest) == _MOVED
        redirect = _live(store, "moved")[SHADOW]
        assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", out.memory_id)
        assert _live(store) == {NS: held}
        return

    async def read_none(*_a: Any, **_kw: Any) -> LabelSet:
        return LabelSet((), (), "bot", "agent")

    monkeypatch.setattr(write, "_write_label", read_none)
    monkeypatch.setattr(labels, "entry_label", read_none)
    if op == "bulk_set":
        # The batch path says a restatement again as an `evidence` event on its row and
        # rewrites no row.
        evidence = _batch_in(monkeypatch)
        (result,) = (await bulk_labels.handle_memory_bulk_set_op(sent)).written
        assert (result.conflict_verdict, result.version) == ("", 0)
        assert evidence == [(NS, held["memory_id"], "evidence")]
        assert _live(store) == {NS: held}
        return
    await handler(_body(value))
    (head,) = _live(store).values()
    assert (head["memory_id"], head["memory_type"]) == (held["memory_id"], kind)
    assert head["version"] > held["version"]
    assert head["reinforcement_count"] == 2
    pinned = {"pinned", "pinned_by"} if op == "pin" else set()
    assert _changed(held, head) == _RESTATED | pinned


@pytest.mark.parametrize("kind", ["decision", "requirement", "hypothesis", "experiment"])
@pytest.mark.parametrize("op", ["set", "pin", "bulk_set", "move"])
async def test_a_held_restatement_of_a_kind_row_in_the_shadow_is_judged_again(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """A person stands behind a decision, requirement, hypothesis or experiment a previous
    build stored in the derived shadow. An agent's restatement of it, sent as a fact
    (memory.set, memory.pin, a memory.bulk_set entry written alone, or memory.move of a
    labelled fact of the same text onto its key) under a label stored apart, lands beside
    it in the shadow and supersedes no row of the namespace, so the key's check passes it;
    it then keeps the held head's type (`_as_held`) and is judged again
    (`write._judge_kind_again`): refused 422 `label_too_wide`, cause `record`, with
    nothing stored. Every write of the key served that row joins its label, so its text
    says to save the content under a type of no kind at another key, one that holds no
    such row (`write._KIND_ROW_HELD_APART`), and for the move of a row stored apart to
    move it to another key, one that holds no such row (`write._KIND_ROW_HELD_MOVE`);
    following it stores the row there in the shadow, the move with a redirect. Fails when
    the restatement is stored in the shadow under the kind's type, apart from the
    namespace's record, when only a decision is judged again, or when the text gives a
    remedy that is refused again."""
    from server.core.errors import LabelTooWideError
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.api.models_move import MemoryMoveInput
    from server.memory.app import bulk_labels
    from server.memory.app import move as move_mod
    from server.memory.store import protection_gate

    value = "we chose the queue"
    _scope(monkeypatch, served=True)
    await _in_shadow(value, kind)
    if op == "move":
        await _in_shadow(value, "semantic", key="moved")
        read_both_names(monkeypatch, store)
    before = list(store.versions)
    monkeypatch.setattr(write, "_write_label", _labelled)
    monkeypatch.setattr(protection_gate, "holds", lambda head: head.memory_key == KEY)
    if op == "bulk_set":

        async def entry_label(*_a: Any, **_kw: Any) -> LabelSet:
            return LABELLED

        monkeypatch.setattr(labels, "entry_label", entry_label)
        sent = MemoryBulkSetInput(
            org=ORG, namespace=NS, entries=[{"memory_key": KEY, "value": value}], **WHO
        )
        out = await bulk_labels.handle_memory_bulk_set_op(sent)
        (result,) = out.written
        assert result.conflict_verdict == "write_refused"
        assert result.next.startswith("VALIDATION_FAILED")
        assert result.next.endswith(_HELD_APART_REMEDY)
    else:
        with pytest.raises(LabelTooWideError) as refused:
            if op == "move":
                moved = MemoryMoveInput(
                    org=ORG, namespace=NS, agent="a", from_key="moved", to_key=KEY
                )
                await move_mod.handle_memory_move(moved)
            else:
                handler = write.handle_memory_set_op if op == "set" else mem.handle_memory_pin_op
                await handler(_body(value))
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
        message = refused.value.message
        assert message.endswith(_MOVE_ELSEWHERE if op == "move" else _HELD_APART_REMEDY)
    assert store.versions == before
    assert {ns: r["memory_type"] for ns, r in _live(store).items()} == {SHADOW: kind}
    # The way out the text gives: another key, one that holds no such row.
    if op == "move":
        (source,) = _live(store, "moved").values()
        elsewhere = MemoryMoveInput(
            org=ORG, namespace=NS, agent="a", from_key="moved", to_key="elsewhere"
        )
        out = await move_mod.handle_memory_move(elsewhere)
        (dest,) = _live(store, "elsewhere").values()
        assert (dest["namespace"], dest["memory_id"]) == (SHADOW, out.memory_id)
        assert _changed(source, dest) == _MOVED
        redirect = _live(store, "moved")[SHADOW]
        assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", out.memory_id)
    else:
        if op == "bulk_set":
            sent = MemoryBulkSetInput(
                org=ORG, namespace=NS, entries=[{"memory_key": "elsewhere", "value": value}], **WHO
            )
            (result,) = (await bulk_labels.handle_memory_bulk_set_op(sent)).written
            assert (result.conflict_verdict, result.next) == ("clear", "")
        else:
            await handler(_body(value, key="elsewhere"))
        (row,) = _live(store, "elsewhere").values()
        assert (row["namespace"], row["memory_type"], row["value"]) == (
            SHADOW,
            "semantic",
            json.dumps(value),
        )
    assert {ns: r["memory_type"] for ns, r in _live(store).items()} == {SHADOW: kind}


@pytest.mark.parametrize("value", ["we chose the log", "we chose the queue"], ids=["new", "same"])
@pytest.mark.parametrize("op", ["set", "pin", "bulk_set"])
@pytest.mark.parametrize(
    ("memory_type", "tags"),
    [("decision", []), ("requirement", []), ("semantic", ["decision"])],
    ids=["decision", "requirement", "tagged"],
)
async def test_a_fact_over_a_kind_row_under_a_label_stored_apart_is_refused(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    memory_type: str,
    tags: list[str],
    op: str,
    value: str,
) -> None:
    """A decision, a requirement or a row tagged a decision is stored in the namespace,
    beside the record a redaction pairs with the namespace's versions of its key. A write
    of that key sent as a fact, with no kind's type or tag (memory.set, memory.pin, or a
    memory.bulk_set entry written alone), new text or the row's own, under a label stored
    apart is refused 422 `label_too_wide`, cause `record`, limit 0, naming the label's
    namespaces, with nothing stored. Its text says to save the content under a type of no
    kind at a key that holds no such row, and the same write at another key is stored in
    the shadow. Fails when the fact lands in the shadow and the kind row of the namespace
    is tombstoned, leaving its record paired with a version no reader is served, or when
    that remedy is refused too."""
    from server.core.errors import LabelTooWideError
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app import bulk_labels

    await mem.handle_memory_set(_body("we chose the queue", memory_type=memory_type, tags=tags))
    before = list(store.versions)
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(write, "_write_label", _labelled)
    text = write.KIND_ROW_LABEL_TEXT.format(names="r1")
    if op == "bulk_set":

        async def entry_label(*_a: Any, **_kw: Any) -> LabelSet:
            return LABELLED

        monkeypatch.setattr(labels, "entry_label", entry_label)
        sent = MemoryBulkSetInput(
            org=ORG, namespace=NS, entries=[{"memory_key": KEY, "value": value}], **WHO
        )
        (result,) = (await bulk_labels.handle_memory_bulk_set_op(sent)).written
        assert (result.conflict_verdict, result.next) == (
            "write_refused",
            f"VALIDATION_FAILED: {text}",
        )
    else:
        handler = write.handle_memory_set_op if op == "set" else mem.handle_memory_pin_op
        with pytest.raises(LabelTooWideError) as refused:
            await handler(_body(value))
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
        assert refused.value.message == text
    assert store.versions == before
    assert {ns: r["memory_type"] for ns, r in _live(store).items()} == {NS: memory_type}
    # The text's other way out: a type of no kind at a key that holds no such row.
    if op == "bulk_set":
        elsewhere = [{"memory_key": "elsewhere", "value": value}]
        sent = MemoryBulkSetInput(org=ORG, namespace=NS, entries=elsewhere, **WHO)
        (result,) = (await bulk_labels.handle_memory_bulk_set_op(sent)).written
        assert (result.conflict_verdict, result.next) == ("clear", "")
    else:
        await handler(_body(value, key="elsewhere"))
    (row,) = _live(store, "elsewhere").values()
    assert (row["namespace"], row["memory_type"]) == (SHADOW, "semantic")
    assert {ns: r["memory_type"] for ns, r in _live(store).items()} == {NS: memory_type}


@pytest.mark.parametrize(
    ("sent_type", "classified", "refused"),
    [("semantic", "decision", True), ("decision", "semantic", False)],
    ids=["classified_a_decision", "classified_a_fact"],
)
async def test_a_classified_write_is_judged_by_the_type_it_is_stored_under(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    sent_type: str,
    classified: str,
    refused: bool,
) -> None:
    """A namespace may register a kind's type for its classify hook, so memory.set with
    `classify` is refused a label stored apart when the hook types the row a decision,
    whatever type the caller sent, and a row the hook types a fact is stored in the
    shadow. Fails when the flag is judged by the type the caller sent."""
    from server.core.errors import LabelTooWideError
    from server.memory.app import classify, namespace_types

    async def configured(*_a: Any) -> tuple[str, str]:
        return "https://classify.example", ""

    async def registered(*_a: Any) -> list[dict[str, Any]]:
        return [{"memory_type": "decision"}, {"memory_type": "semantic"}]

    async def typed(**_kw: Any) -> str:
        return classified

    monkeypatch.setattr(classify, "get_namespace_classify_config", configured)
    monkeypatch.setattr(namespace_types, "list_type_configs", registered)
    monkeypatch.setattr(classify, "classify", typed)
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(write, "_write_label", _labelled)
    sent = MemorySetInput(
        org=ORG,
        namespace=NS,
        memory_key=KEY,
        value="we chose the queue",
        memory_type=sent_type,
        classify=True,
        **WHO,
    )
    if refused:
        with pytest.raises(LabelTooWideError) as refusal:
            await write.handle_memory_set_op(sent)
        assert (refusal.value.extra["cause"], refusal.value.extra["namespaces"]) == (
            "record",
            ["r1"],
        )
        assert store.versions == []
        return
    await write.handle_memory_set_op(sent)
    (row,) = _live(store).values()
    assert (row["namespace"], row["memory_type"]) == (SHADOW, "semantic")


@pytest.mark.parametrize(
    ("memory_type", "tags"),
    [("decision", None), ("semantic", ["decision"])],
    ids=["decision", "tagged_now"],
)
async def test_a_revision_of_a_kind_row_in_the_shadow_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, memory_type: str, tags: Any
) -> None:
    """memory.update_by_id of a decision's row stored in the shadow, or of a shadow row it
    would tag a decision, is refused 422 `label_too_wide`, cause `record`, naming no
    namespace, with nothing stored: a previous build or namespace.restore stored such a
    row there. Fails when the revision stores a decision version in the shadow, apart from
    the namespace's record."""
    from server.core.errors import LabelTooWideError

    _scope(monkeypatch, served=True)
    await _in_shadow("we chose the queue", memory_type)
    before = list(store.versions)
    head = _live(store)[SHADOW]
    sent = MemoryUpdateByIdInput(
        org=ORG, memory_id=str(head["memory_id"]), value="we chose the log", tags=tags
    )
    with pytest.raises(LabelTooWideError) as refused:
        await update_mod.handle_memory_update_by_id(sent)
    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, [])
    assert store.versions == before


# Where the key's row stands before a server rewrite, its type and its tags.
_REWRITTEN = {
    "kind_in_shadow": (SHADOW, "decision", []),
    "tagged_in_shadow": (SHADOW, "semantic", ["decision"]),
    "kind_under_target": (NS, "decision", []),
    "fact_in_shadow": (SHADOW, "semantic", []),
}
# The columns a correction's revise changes on the row it revises; every other column is
# carried from the version it replaces.
_REVISED = {
    "version",
    "value",
    "content_sha256",
    "updated_at",
    "last_reinforced_at",
    "source_class",
    "source_trace",
}


async def _stored_at(where: str, memory_type: str, tags: list[str], **who: str) -> None:
    """The key's row of `memory_type` and `tags` under `where`, written by an in-process
    write that sets no `_kind_row` and judges no row it supersedes: in the shadow, over a
    kind's row of the namespace too, as a previous build or namespace.restore stored a
    kind's row there."""
    body = MemorySetInput(
        org=ORG,
        namespace=NS,
        memory_key=KEY,
        value="we chose the queue",
        memory_type=memory_type,
        tags=tags,
        classify=False,
        **{**WHO, **who},
    )
    body._label = LABELLED if where == SHADOW else None
    # A previous build judged no kind's row the write supersedes.
    with pytest.MonkeyPatch.context() as previous:
        previous.setattr(labels, "retires_kind_row", lambda *_a: False)
        await mem.handle_memory_set(body)


def _revise_of(found: Any) -> dict[str, Any]:
    """A correction plan's `revise` item on `found`, the row its writer reads by id, as
    the plan stores it."""
    from server.core.hashing import served_content_sha256

    target = {"memory_id": str(found.memory_id), "version": int(found.version or 0)}
    target |= {"content_sha256": served_content_sha256(found.value), "memory_key": KEY}
    target |= {"memory_type": found.memory_type, **WHO}
    item = {"item": "fix", "action": "revise", "target": target, "value": "we chose the log"}
    return item | {"citations": [], "conflicting": [], "supports": [], "resolves": []}


def _applied_over(prior: dict[str, Any], row: dict[str, Any]) -> None:
    """`row`, the version a correction's revise stored, compared field by field with
    `prior`, the version it replaced: the revise changes only `_REVISED`, to the item's
    value under the item's trace, and stores the row where `prior` stood."""
    from server.core.hashing import served_content_sha256

    assert {c for c in row if row[c] != prior[c]} == _REVISED
    assert int(row["version"]) > int(prior["version"])
    assert (row["value"], row["content_sha256"]) == (
        '"we chose the log"',
        served_content_sha256("we chose the log"),
    )
    assert (row["source_class"], row["source_trace"]) == ("derived", "correction:c1:fix")


@pytest.mark.parametrize("held", list(_REWRITTEN))
async def test_a_correction_revise_of_a_kind_row_in_the_shadow_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """A correction plan's `revise` writes under the row's type and tags and the label of
    the version its writer is served. Over a decision's row served in the shadow, or a
    row tagged a decision, the plan's check refuses it 422 `label_too_wide`, cause
    `record`, naming the item, and the accept records the item `refused` with that
    reason, with nothing stored. A decision under the target and a fact in the shadow are
    revised where they stand. Fails when the revise stores a decision version in the
    shadow, apart from the namespace's record."""
    from server.core.errors import LabelTooWideError
    from server.knowledge.app import correction_plan as plans
    from server.knowledge.app import corrections_apply

    where, memory_type, tags = _REWRITTEN[held]
    _scope(monkeypatch, served=True)
    await _stored_at(where, memory_type, tags)
    before = list(store.versions)
    prior = _live(store)[where]
    found = await mem.live_row_by_id(ORG, NS, str(prior["memory_id"]))
    assert found is not None
    item = _revise_of(found)
    correction = {"org": ORG, "namespace": NS, "correction_id": "c1"}
    # The accept writes from the head its read serves, here the row the check read.
    if where == SHADOW and labels.is_kind_row(memory_type, tags):
        with pytest.raises(LabelTooWideError) as refused:
            await plans._dry_run(correction, item, found)
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["item"]) == ("record", 0, "fix")
        outcome = await corrections_apply._publish(correction, item, found)
        assert (outcome["state"], outcome["code"], outcome["reason"]) == (
            "refused",
            "VALIDATION_FAILED",
            "label_too_wide",
        )
        assert store.versions == before
        return
    await plans._dry_run(correction, item, found)
    assert store.versions == before
    outcome = await corrections_apply._publish(correction, item, found)
    assert outcome["state"] == "applied"
    (row,) = _live(store).values()
    _applied_over(prior, row)


async def test_a_correction_revise_of_a_shadow_version_its_writer_is_not_served_lands_in_the_target(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision's version in the shadow that the plan's author and its reviewer are not
    served answers as no version: the item they read is the decision under the target,
    the check passes and the accept revises it there, judged on that version alone, and
    retires the version under the other name as any keyed write does. Fails when the
    hidden version refuses the item, or the revise lands in the shadow."""
    from server.knowledge.app import correction_plan as plans
    from server.knowledge.app import corrections_apply

    _scope(monkeypatch, served=True)
    await _stored_at(NS, "decision", [])
    prior = _live(store)[NS]
    hidden = {
        **prior,
        "namespace": SHADOW,
        "version": int(prior["version"]) + 1,
        "label_set_id": LABELLED.label_set_id,
        "input_namespaces": list(LABELLED.entries),
    }
    store.insert("loom.memory", [hidden])
    _scope(monkeypatch, served=False)
    found = await mem.live_row_by_id(ORG, NS, str(prior["memory_id"]))
    assert found is not None and found.namespace == NS
    item = _revise_of(found)
    correction = {"org": ORG, "namespace": NS, "correction_id": "c1"}
    await plans._dry_run(correction, item, found)
    outcome = await corrections_apply._publish(correction, item, found)
    assert outcome["state"] == "applied"
    # The hidden version under the other name goes after the answer.
    await after_write.drain()
    live = _live(store)
    assert list(live) == [NS]
    _applied_over(prior, live[NS])


def _corrections(monkeypatch: pytest.MonkeyPatch, person: str) -> Any:
    """The corrections store in process (`test_corrections.installed_store`), with the
    calls made by `person`, an admin of the namespace."""
    from tests.unit.test_corrections import installed_store

    held = installed_store(monkeypatch)
    _as_person(monkeypatch, person)
    return held


def _as_person(monkeypatch: pytest.MonkeyPatch, person: str) -> None:
    """The calls are made by `person`'s token, an admin of the namespace."""
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    auth = AuthInfo(
        subject=person,
        org=ORG,
        namespaces=(NS,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


async def _opened_with_plan(memory_id: str) -> tuple[str, Any]:
    """A correction opened on a report and the row `memory_id`, and the close that submits
    its plan of one `revise` of that row, as the row's id read serves it."""
    from server.core.hashing import served_content_sha256
    from server.knowledge.api.models_corrections import (
        CorrectionPlanItem,
        KnowledgeCorrectionsCloseInput,
        KnowledgeCorrectionsOpenInput,
    )
    from server.knowledge.app import corrections

    opened = await corrections.handle_knowledge_corrections_open(
        KnowledgeCorrectionsOpenInput(
            org=ORG, namespace=NS, inputs=["report:r1", f"memory:{memory_id}"]
        )
    )
    found = await mem.live_row_by_id(ORG, NS, memory_id)
    assert found is not None
    target = {"memory_id": memory_id, "version": int(found.version or 0)}
    target |= {"content_sha256": served_content_sha256(found.value)}
    item = {"item": "fix", "action": "revise", "target": target, "value": "we chose the log"}
    item |= {"supports": ["report:r1"]}
    close = KnowledgeCorrectionsCloseInput(
        org=ORG,
        namespace=NS,
        correction_id=opened.correction.correction_id,
        result="awaiting_review",
        reason="The handbook says the log.",
        plan=[CorrectionPlanItem.model_validate(item)],
    )
    return opened.correction.correction_id, close


async def test_a_close_with_a_revise_of_a_kind_row_in_the_shadow_stores_no_plan(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.corrections.close` with a plan whose `revise` falls on a decision served
    in the shadow is refused 422 `label_too_wide`, cause `record`, naming the item: the
    correction stays open with no plan, and no memory row is stored. Fails when the plan
    is stored, its check having passed over the decision."""
    from server.core.errors import LabelTooWideError
    from server.knowledge.app import corrections

    _scope(monkeypatch, served=True)
    await _stored_at(SHADOW, "decision", [])
    memory_id = str(_live(store)[SHADOW]["memory_id"])
    held = _corrections(monkeypatch, "ana")
    correction_id, close = await _opened_with_plan(memory_id)
    opened = dict(held.rows[correction_id])
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await corrections.handle_knowledge_corrections_close(close)
    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["item"]) == ("record", 0, "fix")
    assert held.rows[correction_id] == opened
    assert (opened["state"], opened["plan"]) == ("open", "")
    assert store.versions == before


async def test_an_accept_of_a_revise_of_a_kind_row_moved_into_the_shadow_records_it_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan checked while its decision stood under the target, accepted once a previous
    build's write moved the decision into the shadow (`knowledge.corrections.apply`),
    records the item `refused` with the code and the reason alone, no namespace of the
    label among them; the plan stays `awaiting_review` and no memory row is stored. Fails
    when the accept stores the decision's next version in the shadow, or its outcome names
    the label."""
    from server.identity.app.reviewers import Reviewer
    from server.knowledge.api.models_corrections import (
        Correction,
        KnowledgeCorrectionsApplyInput,
    )
    from server.knowledge.app import correction_plan as plans
    from server.knowledge.app import corrections, corrections_apply

    _scope(monkeypatch, served=True)
    await _stored_at(NS, "decision", [])
    memory_id = str(_live(store)[NS]["memory_id"])
    held = _corrections(monkeypatch, "ana")
    correction_id, close = await _opened_with_plan(memory_id)
    await corrections.handle_knowledge_corrections_close(close)
    submitted = held.rows[correction_id]
    assert submitted["plan_state"] == "awaiting_review"
    await _stored_at(SHADOW, "decision", [])
    assert list(_live(store)) == [SHADOW]
    before = list(store.versions)

    async def reviewing(*_a: Any, **_kw: Any) -> Reviewer:
        return Reviewer(frozenset({"erin"}))

    async def independent(*_a: Any, **_kw: Any) -> str:
        return ""

    async def by_id(row: Any, target: dict[str, Any], **_kw: Any) -> Any:
        # The accept's memory.get, which the store in process reads under the target
        # alone: the version in the shadow the reviewer is served, its id as memory.get
        # serves it.
        found = await mem.live_row_by_id(ORG, SHADOW, memory_id)
        return None if found is None else found.model_copy(update={"memory_id": memory_id})

    async def served(*_a: Any, **_kw: Any) -> Correction:
        return Correction.model_construct()

    monkeypatch.setattr(corrections_apply, "reviewer_subjects", reviewing)
    monkeypatch.setattr(corrections, "not_independent", independent)
    monkeypatch.setattr(corrections, "served_to", served)
    monkeypatch.setattr(plans, "exact_row", by_id)
    _as_person(monkeypatch, "erin")
    sent = KnowledgeCorrectionsApplyInput(
        org=ORG,
        namespace=NS,
        correction_id=correction_id,
        approved_sha256=submitted["plan_sha256"],
    )
    await corrections_apply.handle_knowledge_corrections_apply(sent)
    stored = held.rows[correction_id]
    (outcome,) = json.loads(stored["outcomes"])
    assert (outcome["item"], outcome["state"]) == ("fix", "refused")
    assert (outcome["code"], outcome["reason"]) == ("VALIDATION_FAILED", "label_too_wide")
    assert stored["plan_state"] == "awaiting_review"
    assert "r1" not in stored["outcomes"]
    assert store.versions == before


@pytest.mark.parametrize("held", [*_REWRITTEN, "held_kind_restated"])
async def test_a_curator_drafts_rewrite_never_stores_a_kind_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """A curator draft's rewrite (`learnings.review` `rewrite`) stores the reviewer's text
    as a `semantic` row with no tags under the draft's key, only where the reviewer is
    served no live row there (`if_match_sha256: absent`). Over a decision or a row tagged
    one served in the shadow, a decision under the target and a fact in the shadow it
    answers 409 and stores nothing. A text that restates a decision a person stands
    behind in the shadow takes its type (`_as_held`) and is refused 422 `label_too_wide`
    before the precondition, with nothing stored. Fails when the rewrite writes over the
    row it is served, or stores a decision in the shadow."""
    from server.core.errors import LabelTooWideError
    from server.memory.app import curator_draft_review
    from server.memory.store import protection_gate
    from server.tasks.domain.session_runs import PASS_AGENT

    restated = held == "held_kind_restated"
    where, memory_type, tags = _REWRITTEN["kind_in_shadow" if restated else held]
    _scope(monkeypatch, served=True)
    await _stored_at(where, memory_type, tags, agent=PASS_AGENT)
    before = list(store.versions)
    draft = {"memory_key": KEY, "candidate_id": "d1", "evidence": ""}
    text = "we chose the queue" if restated else "we chose the log"
    sent = curator_draft_review.rewrite_fact(ORG, NS, draft, text)
    assert (sent.memory_type, sent.tags, sent.if_match_sha256) == ("semantic", [], "absent")
    if restated:
        monkeypatch.setattr(protection_gate, "holds", lambda head: True)
        with pytest.raises(LabelTooWideError) as refused:
            await write.handle_memory_set(sent)
        assert refused.value.extra["cause"] == "record"
    else:
        with pytest.raises(HTTPException) as conflict:
            await write.handle_memory_set(sent)
        assert conflict.value.status_code == 409
    assert store.versions == before


@pytest.mark.parametrize("held", list(_REWRITTEN))
async def test_an_amend_of_a_kind_row_in_the_shadow_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """memory.amend stores a past span's text, and a copy of the head above it, where the
    key's head is stored. A decision's row, or one tagged a decision, in the shadow, where
    a previous build or namespace.restore stored it, is refused 422 `label_too_wide`, cause
    `record`, naming no namespace, with nothing stored, saying to write the current text
    again from a call that reads none of the label and amend that; a decision under the
    target and a fact in the shadow are amended where they stand. Fails when the amend
    stores a decision version in the shadow, apart from the namespace's record, or advises
    memory.set, whose corrected text would replace the current belief."""
    from server.core.errors import LabelTooWideError
    from server.memory.api.models_crud import MemoryAmendInput
    from server.memory.app import amend

    where, memory_type, tags = _REWRITTEN[held]
    _scope(monkeypatch, served=True)
    await _stored_at(where, memory_type, tags)
    stored: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], heads: Any, **_kw: Any) -> None:
        # The insert's fences are not this case's subject: the rows land as sent.
        stored.extend(rows)
        store.insert("loom.memory", rows)

    async def passes(*_a: Any, **_kw: Any) -> None:
        return None

    async def none_unserved(*_a: Any, **_kw: Any) -> tuple[()]:
        return ()

    async def candidates(input: Any, _ch: Any) -> list[dict[str, Any]]:
        # The key's live rows under the target and the shadow's sets the scope admits, as
        # memory.update's resolution reads them (`label_scope.where`).
        scope = await label_scope.scope(ORG, [NS])
        return [
            r
            for r in store.final().values()
            if r["memory_key"] == KEY
            and r["namespace"] in (NS, SHADOW)
            and r["tombstoned_at"] is None
            and label_scope.admits(r, scope, table="loom.memory")
        ]

    monkeypatch.setattr(amend, "live_rows_for_key", candidates)
    monkeypatch.setattr(amend, "refuse_blacklisted", passes)
    monkeypatch.setattr(amend, "unserved_over", none_unserved)
    monkeypatch.setattr(amend, "_mirror_start", passes)
    monkeypatch.setattr(mr, "insert_versions_over_heads", insert)
    before = list(store.versions)
    now = datetime.now(UTC)
    sent = MemoryAmendInput(
        org=ORG,
        namespace=NS,
        memory_key=KEY,
        value="we chose the log",
        valid_from=now - timedelta(days=9),
        valid_to=now - timedelta(days=5),
        **WHO,
    )
    if held in ("kind_in_shadow", "tagged_in_shadow"):
        with pytest.raises(LabelTooWideError) as refused:
            await amend.handle_memory_amend(sent)
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, [])
        # What to do: the current text written again where it pairs with a record, then
        # amended; never memory.set with the corrected text, which replaces the current one.
        message = refused.value.message
        assert "memory.amend" in message and "memory.set" not in message
        assert message.endswith(
            "Write the key's current text again from a call that reads none of the label and "
            "is served no labelled version of the key, then amend that."
        )
        assert (stored, store.versions) == ([], before)
        return
    head = store.head(memory_key=KEY, namespace=where)
    assert head is not None
    out = await amend.handle_memory_amend(sent)
    assert out.amended
    # Read back: the correction and the head's copy above it, both of the head's id under
    # its namespace, type and tags, every other column the head's but those the amend sets.
    correction, copy = store.versions[len(before) :]
    assert store.head(memory_key=KEY, namespace=where) == copy
    assert (correction["version"], copy["version"]) == (
        out.correction_version,
        out.head_version,
    )
    assert head["version"] < correction["version"] < copy["version"]
    assert {c for c in head if correction[c] != head[c]} == {
        "version",
        "value",
        "content_sha256",
        "updated_at",
        "valid_at",
        "valid_to",
        "source_trace",
    }
    span = (sent.valid_from, sent.valid_to)
    assert (correction["valid_at"], correction["valid_to"]) == tuple(
        t.astimezone(UTC).replace(tzinfo=None, microsecond=0) for t in span
    )
    assert (correction["value"], correction["content_sha256"]) == (
        '"we chose the log"',
        out.content_sha256,
    )
    assert correction["source_trace"] == "amend:"
    assert {c for c in head if copy[c] != head[c]} == {"version"}


# x's kept label with no namespace entry: a disclosure's copy of a row under it is stored in
# the target.
KEPT_ALONE = LabelSet((label_scope.kept_entry(X),), (), "person", "person")
# The label a disclosure's copy of a row kept under `KEPT` is stored under, in the shadow.
_DISCLOSED = {SHADOW: LabelSet(("r1#0",), (), "person", "person")}
# The columns a disclosure's copy changes on the kept row whose text it restates, beside its
# namespace when it lands in the target.
_COPIED = {
    "version",
    "label_set_id",
    "input_namespaces",
    "updated_at",
    "last_reinforced_at",
    "mentioned_at",
    "reinforcement_count",
}


# A kept row by its label, type and tags, and where its disclosure's copy lands: '' where
# the disclosure is refused.
_DISCLOSED_ROWS = pytest.mark.parametrize(
    ("kept", "memory_type", "tags", "lands"),
    [
        (KEPT, "decision", [], ""),
        (KEPT, "semantic", ["decision"], ""),
        (KEPT, "semantic", [], SHADOW),
        (KEPT_ALONE, "decision", [], NS),
    ],
    ids=["kind_apart", "tagged_apart", "fact_apart", "kind_under_target"],
)


async def _kept_held(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    kept: LabelSet,
    memory_type: str,
    tags: list[str],
) -> tuple[dict[str, Any], Any]:
    """x's kept version of the key under `kept`, in the shadow over the shared version it
    retired, as stored and as the disclosure reads it by id, under its own name."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("we chose the queue", memory_type=memory_type, tags=tags))
    shared = _live(store)[NS]
    held = {
        **shared,
        "namespace": SHADOW,
        "version": int(shared["version"]) + 1,
        "label_set_id": kept.label_set_id,
        "input_namespaces": list(kept.entries),
    }
    gone = datetime(2030, 1, 1, tzinfo=UTC)
    store.insert(
        "loom.memory", [held, {**shared, "version": held["version"], "tombstoned_at": gone}]
    )
    _kept_scope(monkeypatch, kept)
    row = await mem.live_row_by_id(ORG, SHADOW, str(held["memory_id"]))
    assert row is not None and row.namespace == SHADOW
    return held, row


@_DISCLOSED_ROWS
async def test_a_kept_kind_rows_disclosure_stored_apart_is_refused(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    kept: LabelSet,
    memory_type: str,
    tags: list[str],
    lands: str,
) -> None:
    """A kept row's disclosure copies it into the target over memory.set, keeping its type
    and tags, under its label without the kept entry: in the target's shadow where that
    label still names a namespace. A decision's row, or one tagged a decision, whose copy
    would be stored there is refused 422 `label_too_wide`, cause `record`, with nothing
    stored; a fact's copy is stored there, and a decision whose label names only its
    person is copied into the target. Fails when the copy stores a decision version in the
    shadow, apart from the namespace's record."""
    from server.core.errors import LabelTooWideError
    from server.memory.app import disclose_row

    held, row = await _kept_held(store, monkeypatch, kept, memory_type, tags)
    before = list(store.versions)
    if not lands:
        with pytest.raises(LabelTooWideError) as refused:
            await disclose_row._publish_copy(row, NS, ())
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
        assert store.versions == before
        return
    await disclose_row._publish_copy(row, NS, ())
    # The copy, the one live row the write stored, compared column by column with the kept
    # row: its next version under the label without the kept entry, its text restated.
    (copied,) = [r for r in store.versions[len(before) :] if r["tombstoned_at"] is None]
    assert set(copied) == set(held)
    changed = {c for c in held if held[c] != copied[c]}
    assert changed == _COPIED | ({"namespace"} if lands == NS else set())
    assert copied["namespace"] == lands and int(copied["version"]) > int(held["version"])
    published = _DISCLOSED.get(lands, LabelSet((), (), "person", "person"))
    assert (copied["label_set_id"], copied["input_namespaces"]) == (
        published.label_set_id,
        list(published.entries),
    )
    assert copied["reinforcement_count"] == held["reinforcement_count"] + 1
    assert (copied["source_class"], copied["source_trace"]) == ("asserted", "")
    assert (copied["memory_type"], copied["tags"], copied["value"]) == (
        memory_type,
        tags,
        '"we chose the queue"',
    )


ITEM = label_scope.ItemRef("docs~mirror", "doc://plan")
# The disclosure's own words for a kind's row it would store apart: its label's namespaces,
# nothing published, and how to publish the text.
_KIND_ROW_REFUSED = labels.KIND_ROW_STORED + (
    " Published, this row would be stored under its label, which names namespaces not every "
    "reader of the target reads: r1. Nothing was published. Save the text with memory.set "
    "under a type of no kind and without the `decision` tag to publish it."
)


def _disclosing(
    monkeypatch: pytest.MonkeyPatch, row: Any, *, writes: bool | None = None, kept: bool = True
) -> dict[str, list[Any]]:
    """`handle_disclosure_by_id` over x's kept `row` (labelled, not kept, unless `kept`),
    its target `c`, every check of the disclosure passed (`disclosure.decide`, a preview
    for a dry run): each item set stored (`labels.record_opaque_item_set`), each disclosure
    recorded and each request closed. With `writes`, `disclosure.decide` runs as it is,
    over facts that pass each check it reads but writer on the target, held as `writes`
    says, readers it cannot name and the hash `_disclosure`'s confirm sends."""
    from server.memory.api.models_labels import DisclosurePreview
    from server.memory.app import disclose_row, disclosure
    from server.memory.domain.labels import RevisedRow

    seen: dict[str, list[Any]] = {"item_sets": [], "recorded": [], "closed": []}

    async def read_row(input: Any) -> Any:
        return disclose_row._Read(row, NS, ())

    async def gate(op: str) -> None:
        return None

    async def revised(org: str, r: Any) -> RevisedRow:
        return RevisedRow(items=(ITEM,), kept=kept, person=X if kept else "", home=NS)

    async def decide(subject: Any, sent: Any, *, dry_run: bool, preview_sha256: Any) -> Any:
        return DisclosurePreview(item_count=1, preview_sha256="0" * 64) if dry_run else None

    async def insert_items(org: str, set_id: int, items: Any) -> None:
        seen["item_sets"].append(tuple(items))

    async def record(subject: Any, published: Any) -> None:
        seen["recorded"].append(published)

    async def close(org: str, memory_id: str, target: str) -> None:
        seen["closed"].append(memory_id)

    monkeypatch.setattr(disclose_row, "_read_row", read_row)
    monkeypatch.setattr(disclose_row, "gate_row", gate)
    monkeypatch.setattr(disclose_row.labels, "revised_row", revised)
    if writes is None:
        monkeypatch.setattr(disclosure, "decide", decide)
    else:

        async def ready() -> bool:
            return True

        async def may_disclose(org: str, items: Any, *, decision: bool = False) -> bool:
            return True

        async def writes_target(org: str, target: str, **_kw: Any) -> bool:
            return writes

        async def people_reading(org: str, target: str) -> None:
            return None  # too many to name: the preview runs no item check

        monkeypatch.setattr(disclosure.labels, "per_item_ready", ready)
        monkeypatch.setattr(disclosure, "person_session", lambda: True)
        monkeypatch.setattr(disclosure, "may_disclose", may_disclose)
        monkeypatch.setattr(disclosure, "writes_target", writes_target)
        monkeypatch.setattr(disclosure.readers, "people_reading", people_reading)
        monkeypatch.setattr(disclosure, "preview_hash", lambda subject, people: "0" * 64)
    monkeypatch.setattr(labels, "_insert_items", insert_items)
    monkeypatch.setattr(disclosure, "record", record)
    monkeypatch.setattr(disclose_row.publish_requests, "close_on_disclosure", close)
    return seen


def _disclosure(row: Any, *, confirm: bool) -> Any:
    """`memory.update_by_id` with `disclosure` of `row` to `c`: the preview, or its confirm."""
    from server.memory.api.models_labels import Disclosure
    from server.memory.app import disclose_row, disclosure

    if confirm:
        fields: dict[str, Any] = {
            "disclosure": Disclosure(target=NS, disclose_items=[disclosure.item_id(ITEM)]),
            "preview_sha256": "0" * 64,
        }
    else:
        fields = {"disclosure": Disclosure(target=NS), "dry_run": True}
    input = MemoryUpdateByIdInput(org=ORG, memory_id=str(row.memory_id), **fields)
    assert input.disclosure is not None
    return disclose_row.handle_disclosure_by_id(input, input.disclosure)


@_DISCLOSED_ROWS
async def test_a_kept_kind_rows_disclosure_is_refused_at_its_preview(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    kept: LabelSet,
    memory_type: str,
    tags: list[str],
    lands: str,
) -> None:
    """The preview of a kept decision's, or a kept row tagged a decision, whose copy would
    be stored apart is refused 422 `label_too_wide`, cause `record`, naming the label's
    namespaces, as its confirm is, before the confirm stores the item set its record would
    name; the others are previewed, and their confirm copies the row where it lands,
    records the disclosure under the copy and closes the row's requests to the target.
    Fails when a preview answers a disclosure its confirm is refused, or the confirm stores
    anything first."""
    from server.core.errors import LabelTooWideError

    held, row = await _kept_held(store, monkeypatch, kept, memory_type, tags)
    seen = _disclosing(monkeypatch, row)
    before = list(store.versions)
    if lands:
        out = await _disclosure(row, confirm=False)
        assert (out.updated, out.dry_run, out.disclosure_preview.item_count) == (False, True, 1)
        assert store.versions == before
        out = await _disclosure(row, confirm=True)
        assert (out.updated, out.dry_run) == (True, False)
        (copied,) = [r for r in store.versions[len(before) :] if r["tombstoned_at"] is None]
        assert (copied["namespace"], copied["memory_id"]) == (lands, held["memory_id"])
        assert int(copied["version"]) > int(held["version"])
        (published,) = seen["recorded"]
        assert (published["namespace"], published["version"]) == (lands, copied["version"])
        assert seen["item_sets"] == [(ITEM,)]
        assert seen["closed"] == [str(held["memory_id"])]
        return
    for confirm in (False, True):
        with pytest.raises(LabelTooWideError) as refused:
            await _disclosure(row, confirm=confirm)
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
        assert refused.value.message == _KIND_ROW_REFUSED
    assert seen == {"item_sets": [], "recorded": [], "closed": []}
    assert store.versions == before


@pytest.mark.parametrize("confirm", [False, True], ids=["preview", "confirm"])
async def test_a_kept_kind_rows_disclosure_is_refused_after_the_disclosures_own_checks(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, confirm: bool
) -> None:
    """`disclosure.decide` runs as it is: a caller who does not write the target is refused
    403 `disclosure_not_allowed`, not the 422 that names the kept decision's label, and
    one who writes it is refused the 422; neither refusal stores, records or closes
    anything. Fails when the kind's refusal comes before the disclosure's own checks."""
    from server.core.errors import AuthInsufficientError, LabelTooWideError

    _, row = await _kept_held(store, monkeypatch, KEPT, "decision", [])
    seen = _disclosing(monkeypatch, row, writes=False)
    before = list(store.versions)
    with pytest.raises(AuthInsufficientError) as denied:
        await _disclosure(row, confirm=confirm)
    assert (denied.value.status_code, denied.value.extra["reason"]) == (
        403,
        "disclosure_not_allowed",
    )
    assert "namespaces" not in denied.value.extra
    assert seen == {"item_sets": [], "recorded": [], "closed": []}
    assert store.versions == before
    seen = _disclosing(monkeypatch, row, writes=True)
    with pytest.raises(LabelTooWideError) as refused:
        await _disclosure(row, confirm=confirm)
    assert (refused.value.extra["cause"], refused.value.extra["namespaces"]) == ("record", ["r1"])
    assert seen == {"item_sets": [], "recorded": [], "closed": []}
    assert store.versions == before


async def test_a_kept_kind_rows_confirm_over_a_version_that_moved_is_refused_at_its_write(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """x's kept decision, read under a label that names only x, has a newer kept version
    under a label naming a namespace by the confirm's write: the write, served that
    version, would store the copy in the shadow, and is refused 422 `label_too_wide`,
    cause `record`, in the disclosure's own words. No disclosure is recorded and no request
    closed; the item set the confirm stored before its write stays, named by nothing. Fails
    when the confirm's write judges the row as read rather than the version it is
    served."""
    from server.core.errors import LabelTooWideError

    held, row = await _kept_held(store, monkeypatch, KEPT_ALONE, "decision", [])
    moved = {
        **held,
        "version": int(held["version"]) + 1,
        "label_set_id": KEPT.label_set_id,
        "input_namespaces": list(KEPT.entries),
    }
    store.insert("loom.memory", [moved])
    _kept_scope(monkeypatch, KEPT)
    seen = _disclosing(monkeypatch, row)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await _disclosure(row, confirm=True)
    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
    assert refused.value.message == _KIND_ROW_REFUSED
    assert seen == {"item_sets": [(ITEM,)], "recorded": [], "closed": []}
    assert store.versions == before
    assert _live(store) == {SHADOW: moved}


@pytest.mark.parametrize(
    ("memory_type", "tags"),
    [("decision", []), ("semantic", ["decision"]), ("semantic", [])],
    ids=["kind", "tagged", "fact"],
)
async def test_a_labelled_kind_rows_disclosure_in_the_shadow_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, memory_type: str, tags: list[str]
) -> None:
    """A labelled row's disclosure rewrites it in place under its label without its item
    set (`declassify.drop_items`): in the shadow while that label still names a namespace.
    A decision's row, or one tagged a decision, labelled so is refused 422
    `label_too_wide`, cause `record`, at the preview and the confirm, in the disclosure's
    own words, before the confirm stores the item set its record would name; a fact is
    previewed. Fails when the rewrite stores a decision version in the shadow, apart from
    the namespace's record."""
    from server.core.errors import LabelTooWideError

    label = _DISCLOSED[SHADOW]
    _, row = await _kept_held(store, monkeypatch, label, memory_type, tags)
    seen = _disclosing(monkeypatch, row, kept=False)
    before = list(store.versions)
    if not tags and memory_type == "semantic":
        out = await _disclosure(row, confirm=False)
        assert (out.updated, out.dry_run, out.disclosure_preview.item_count) == (False, True, 1)
    else:
        for confirm in (False, True):
            with pytest.raises(LabelTooWideError) as refused:
                await _disclosure(row, confirm=confirm)
            extra = refused.value.extra
            assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
            assert refused.value.message == _KIND_ROW_REFUSED
    assert seen == {"item_sets": [], "recorded": [], "closed": []}
    assert store.versions == before


def _fields_of(input: Any) -> dict[str, Any]:
    """The fields a record write stated, by name."""
    return {name: f.value for name, f in input.fields.items() if f.state == "value"}

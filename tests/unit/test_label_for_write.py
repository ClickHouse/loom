"""A write's label from its evidence (`server.memory.app.labels.label_for_write`), with
the run records, label state, reach and item reads faked: which refusal wins, what a
stable op stores instead, and what an unreadable or unverifiable item does."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable, NamespaceLabelFacts
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    DerivationPendingError,
    DerivationRequiredError,
    DerivationUnknownError,
    DerivedFromMirrorError,
    LabelTooWideError,
    OverloadedError,
    ValidationError,
)
from server.core.label_scope import GrantFacts, ItemRef
from server.knowledge.app import document_reads
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import labels, run_reads, write
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import BeginRow, RunReads, ServedEntry
from server.observability import run_context
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
DELEGATED = principal_of(Claims("p1@example.com", token_id="jti-d", act="sa:x"))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
# The ops read as storing no content: the per-item step has its own cases
# (`test_per_item_write.py`).
STABLE = SimpleNamespace(name="memory.set", maturity="stable", ingest=False, stores_content=False)
EXPERIMENTAL = SimpleNamespace(
    name="knowledge.upsert", maturity="experimental", ingest=False, stores_content=False
)
INGEST = SimpleNamespace(
    name="knowledge.source.worker.put", maturity="experimental", ingest=True, stores_content=False
)
MIRROR = "acl-0123456789abcdef01234567"


def _reads(
    *names: str, key: str = "k", incomplete: bool = False, truncated: bool = False
) -> RunReads:
    return RunReads(
        run_key=key,
        begin=None,
        entries=frozenset(f"{n}#0" for n in names),
        audiences=frozenset({""}),
        chain=(key,),
        recorded=bool(names),
        incomplete=incomplete,
        truncated=truncated,
    )


class World:
    """The records and state a label reads, each a dict a test fills."""

    def __init__(self) -> None:
        self.records: dict[str, RunReads] = {}
        self.begins: dict[str, BeginRow] = {}
        self.reach: dict[str, bool | None] = {}
        self.memory: dict[tuple[str, str], Any] = {}
        self.documents: dict[tuple[str, str], Any] = {}
        self.everyone: set[str] = set()
        self.default_label: set[str] = set()
        self.read_keys: list[str] = []
        self.reach_asked: list[str] = []
        self.counted: list[tuple[str, ...]] = []
        self.fail_records = self.fail_state = False
        self.companions: set[tuple[str, str]] = set()
        # Whether every live build stores labels, and applies removals.
        self.labels_ready = self.removals_ready = True
        # The targets whose settings label people's writes.
        self.person_writes: set[str] = set()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()
    run_reads._families.clear()

    async def reads_of(
        org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
    ) -> RunReads:
        w.read_keys.append(key)
        if w.fail_records:
            raise run_reads.RunReadsUnavailable("down")
        return w.records.get(key, _reads(key=key))

    async def begin_of(org: str, key: str) -> BeginRow | None:
        return w.begins.get(key) if org == ORG else None

    async def entries_of(org: str, names: Any, *, bot: str = "") -> list[ServedEntry]:
        return [ServedEntry(n, 0) for n in sorted(names)]

    async def grant_facts(org: str, target: str, names: Any) -> GrantFacts:
        if w.fail_state:
            raise LabelStateUnavailable()
        return GrantFacts(
            target=target,
            default_label=frozenset(w.default_label),
            granted_everyone=frozenset(set(names) & w.everyone),
        )

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        w.reach_asked.append(namespace)
        return w.reach.get(namespace, True)

    async def get_by_key(identity: Any, key: str, **_: Any) -> Any:
        return w.memory.get((identity.namespace, key))

    async def readable_head(org: str, namespace: str, uri: str) -> Any:
        return w.documents.get((namespace, uri))

    async def companion_of(org: str, parent: str, child: str) -> bool:
        return (parent, child) in w.companions

    monkeypatch.setattr(run_reads, "reads_of", reads_of)
    monkeypatch.setattr(run_reads, "entries_of", entries_of)
    monkeypatch.setattr(run_reads, "companion_of", companion_of)
    monkeypatch.setattr(run_reads, "_reads", lambda: SimpleNamespace(begin_of=begin_of))
    monkeypatch.setattr(labels.namespace_labels, "grant_facts", grant_facts)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        if w.fail_state:
            raise LabelStateUnavailable()
        return {n: NamespaceLabelFacts(label_person_writes=n in w.person_writes) for n in names}

    monkeypatch.setattr(labels.namespace_labels, "facts", facts)

    async def labels_ready() -> bool:
        return w.labels_ready

    async def removals_ready() -> bool:
        return w.removals_ready

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(labels.namespace_labels, "label_writes_ready", labels_ready)
    monkeypatch.setattr(labels.namespace_labels, "removals_ready", removals_ready)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(document_reads, "readable_head", readable_head)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(
        labels.metrics, "count_write_derivation_missing", lambda op: w.counted.append((op,))
    )
    monkeypatch.setattr(
        labels.metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: w.counted.append((op, declaration)),
    )
    yield w
    run_reads._families.clear()


def _ctx(p: Any = BOT, op: Any = STABLE, audience: str = "") -> labels.WriteContext:
    return labels.WriteContext(ORG, "c", op, None, p, audience)


async def _label(
    p: Any = BOT,
    op: Any = STABLE,
    *,
    refs: tuple[str, ...] = (),
    run: str = "",
    names: tuple[str, ...] | None = None,
    audience: str = "",
) -> Any:
    declared = labels.Declared(tuple(labels.parse_ref(r) for r in refs), run, names)
    return await labels.label_for_write(_ctx(p, op, audience), declared)


def _row(namespace: str, entries: tuple[str, ...] = (), removed: tuple[str, ...] = ()) -> Any:
    return SimpleNamespace(namespace=namespace, input_namespaces=entries, reach_removed=removed)


async def test_an_unreadable_run_record_is_derivation_pending(world: World) -> None:
    world.fail_records = True
    with pytest.raises(DerivationPendingError) as e:
        await _label()
    assert (e.value.extra["retry_after_s"], e.value.extra["reason"]) == (5, "derivation_pending")
    assert e.value.status_code == 503 and e.value.headers() == {"Retry-After": "5"}


async def test_unreadable_label_state_is_derivation_pending(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    world.fail_state = True
    with pytest.raises(DerivationPendingError):
        await _label()


async def test_a_stable_op_stores_an_undeclared_bot_write_unchecked(world: World) -> None:
    got = await _label(op=STABLE)
    assert (got.checked, got.unchecked_reason, got.entries) == (False, "derivation_required", ())
    assert world.counted == [("memory.set",)]
    assert labels.reply_fields(got) == {
        "label_checked": False,
        "label_unchecked_reason": "derivation_required",
        "input_namespaces": [],
    }


async def test_an_experimental_op_refuses_an_undeclared_bot_write(world: World) -> None:
    with pytest.raises(DerivationRequiredError) as e:
        await _label(op=EXPERIMENTAL)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.DERIVATION_REQUIRED_TEXT,
        "reason": "derivation_required",
        "namespaces": [],
    }
    assert e.value.mcp_message == labels.DERIVATION_REQUIRED_MCP_TEXT
    assert world.counted == []


async def test_a_label_naming_a_namespace_waits_for_every_build_to_store_it(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("r1", "c")
    world.labels_ready = False
    with pytest.raises(OverloadedError) as e:
        await _label()
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("rollout_incomplete", 30)
    assert e.value.to_detail()["message"] == machines.ROLLOUT_INCOMPLETE
    world.labels_ready = True
    got = await _label()
    assert got.entries == ("r1#0",)


async def test_a_removal_waits_for_every_build_to_apply_removals(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("c", "e1")
    world.everyone = {"e1"}
    world.removals_ready = False
    with pytest.raises(OverloadedError) as e:
        await _label(op=EXPERIMENTAL)
    assert e.value.extra["reason"] == "rollout_incomplete"
    world.records["tok:jti-x::"] = _reads("c")
    assert (await _label(op=EXPERIMENTAL)).reach_removed == ()


async def test_every_other_refusal_comes_before_the_fleet_gate(world: World) -> None:
    world.labels_ready = world.removals_ready = False
    world.records["tok:jti-x::"] = _reads("r1", MIRROR)
    with pytest.raises(DerivedFromMirrorError) as mirror:
        await _label()
    assert mirror.value.extra["namespaces"] == [MIRROR]
    world.records["tok:jti-x::"] = _reads(*(f"r{i:02}" for i in range(20)))
    with pytest.raises(LabelTooWideError) as wide:
        await _label()
    assert (wide.value.extra["cause"], wide.value.extra["limit"]) == ("width", 16)
    assert len(wide.value.extra["namespaces"]) == 20
    with pytest.raises(DerivationUnknownError):
        await _label(run="never-begun")


async def test_removed_namespaces_leave_an_empty_label(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("c", "e1", "k")
    world.everyone, world.default_label = {"e1"}, {"k"}
    got = await _label(op=EXPERIMENTAL)
    assert got.checked and got.entries == ()
    assert got.reach_removed == ("e1#0:everyone", "k#0:default_label")


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param({"names": ("c~derived",)}, id="labels"),
        pytest.param({"refs": ("memory:c~derived/k",)}, id="memory item"),
        pytest.param({"refs": ("knowledge:c~derived/a.md",)}, id="knowledge item"),
    ],
)
async def test_a_shadow_name_is_refused_before_any_read(
    world: World, declared: dict[str, Any]
) -> None:
    for held in (None, _row("c~derived")):
        world.memory[("c~derived", "k")] = held
        with pytest.raises(ValidationError) as e:
            await _label(**declared)
        assert e.value.to_detail() == {
            "code": "VALIDATION_FAILED",
            "message": labels.LABEL_SHADOW_TEXT,
            "reason": "label_shadow",
        }
    assert world.reach_asked == [] and world.read_keys == []


async def test_derived_from_complete_is_refused(world: World) -> None:
    declared = labels.Declared((), "", (), complete=True)
    with pytest.raises(ValidationError) as e:
        await labels.label_for_write(_ctx(), declared)
    assert e.value.extra == {"reason": "declares_derivation_required"}


async def test_an_unreadable_item_answers_as_a_missing_one(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("c")
    world.reach["r1"] = False
    world.memory[("r1", "k")] = _row("r1")
    unreadable = await _label(refs=("memory:r1/k",))
    world.reach["r1"] = True
    world.memory.pop(("r1", "k"))
    missing = await _label(refs=("memory:r1/k",))
    assert unreadable == missing and unreadable.entries == ()


async def test_a_readable_item_adds_its_namespace_label_and_removals(world: World) -> None:
    world.memory[("r1", "k")] = _row("r1", ("r2#0",), ("r3#4:everyone",))
    world.documents[("c", "a.md")] = _row("c")
    got = await _label(refs=("memory:r1/k", "knowledge:c/a.md"))
    assert got.entries == ("r1#0", "r2#0", "r3#4")


async def test_an_unverifiable_item_reach_is_derivation_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.reach["r1"] = None
    stored: list[Any] = []

    async def handle_memory_set(input: Any, **_: Any) -> Any:
        stored.append(input)
        return MemorySetOutput(version=1)

    monkeypatch.setattr(write, "handle_memory_set", handle_memory_set)
    monkeypatch.setattr(
        labels.WriteContext, "current", classmethod(lambda cls, org, target, op, **kw: _ctx())
    )
    body = MemorySetInput(
        org=ORG, namespace="c", agent="a", memory_key="k", value="v", derived_from=["memory:r1/k"]
    )
    with pytest.raises(DerivationPendingError) as e:
        await write.handle_memory_set_op(body)
    assert e.value.extra["retry_after_s"] == 5 and stored == []


async def test_a_bots_own_session_run_without_begin_row_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s1")
    world.records["run:s1"] = _reads("c", key="run:s1", incomplete=True)
    got, present = await labels._run_reads(_ctx(), BOT, labels_run=True, items=False)
    assert present and got.incomplete and got.entries == frozenset({"c#0"})
    monkeypatch.setattr(run_context, "claimed_run", lambda: "other")
    got, present = await labels._run_reads(_ctx(), BOT, labels_run=True, items=False)
    assert got.recorded is False and not present


async def test_a_run_of_another_family_labels_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "y0")
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.records["run:y0"] = _reads("r1", key="run:y0")
    assert (await labels._run_reads(_ctx(), BOT, labels_run=True, items=False))[0].recorded is False
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    run_reads._families.clear()
    got, _ = await labels._run_reads(_ctx(), BOT, labels_run=True, items=False)
    assert got.entries == frozenset({"r1#0"})


@pytest.mark.parametrize(
    ("begin", "family"),
    [
        pytest.param(None, "sa:x", id="no begin row"),
        pytest.param(timedelta(days=31), "sa:x", id="past retention"),
        pytest.param(timedelta(0), "sa:y", id="another writer"),
    ],
)
async def test_a_run_the_writer_may_not_cite_is_unknown(
    world: World, begin: timedelta | None, family: str
) -> None:
    if begin is not None:
        world.begins["run:y0"] = BeginRow(family, naive_utc_now() - begin)
    with pytest.raises(DerivationUnknownError) as e:
        await run_reads.cited(ORG, "y0", BOT)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": run_reads.DERIVATION_UNKNOWN_TEXT,
        "reason": "derivation_unknown",
        "namespaces": [],
    }


async def test_a_run_of_another_org_is_unknown(world: World) -> None:
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    with pytest.raises(DerivationUnknownError):
        await run_reads.cited("other-org", "y0", BOT)


async def test_a_companion_writer_cites_the_bots_run(world: World) -> None:
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.records["run:y0"] = _reads("r1", key="run:y0")
    world.companions.add(("sa:y", "sa:x"))
    got = await run_reads.cited(ORG, "y0", BOT)
    assert got.entries == frozenset({"r1#0"})


async def test_a_person_citing_another_persons_run_is_unknown(world: World) -> None:
    world.begins["run:q0"] = BeginRow("p2@example.com", naive_utc_now())
    with pytest.raises(DerivationUnknownError):
        await _label(PERSON, run="q0")


async def test_a_cited_run_that_read_nothing_declares_external_content(world: World) -> None:
    world.begins["run:x0"] = BeginRow("sa:x", naive_utc_now())
    got = await _label(op=EXPERIMENTAL, run="x0")
    assert (got.declaration, got.derived_from_run, got.checked) == ("external", "x0", True)
    assert world.counted == [("knowledge.upsert", "external")]


async def test_a_delegated_write_reads_the_token_run_of_its_delegator(world: World) -> None:
    world.records["tok:jti-d:p1@example.com:user:p2"] = _reads("c")
    await _label(DELEGATED, audience="user:p2")
    assert world.read_keys == ["tok:jti-d:p1@example.com:user:p2"]
    world.read_keys.clear()
    await _label(BOT)
    assert world.read_keys == ["tok:jti-x::"]


async def test_a_person_reads_no_run_and_is_never_refused_for_no_declaration(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p0")
    got = await _label(PERSON, op=EXPERIMENTAL)
    assert got.checked and got.entries == () and world.read_keys == []


def test_audit_fields_carry_the_label_and_the_sent_references() -> None:
    label = labels.LabelSet((), (), "bot", "service_account", declaration="external")
    assert labels.audit_fields(label, ["memory:r1/k"]) == {
        "writer_rule": "bot",
        "writer_kind": "service_account",
        "label_checked": True,
        "label_unchecked_reason": "",
        "declaration": "external",
        "derived_from_run": "",
        "derived_from": ["memory:r1/k"],
    }
    assert "derived_from" not in labels.audit_fields(label, [])
    assert labels.audit_fields(None, []) == {}


async def _receipt(monkeypatch: pytest.MonkeyPatch, body: MemorySetInput) -> dict[str, Any]:
    """The audit row memory.set's receipt of `body` emits."""
    from server.memory.app import set_commit
    from server.observability import audit

    emitted: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        emitted.append(row)

    monkeypatch.setattr(set_commit.pg, "enabled", lambda: False)
    monkeypatch.setattr(audit, "emit_strict", emit)
    await set_commit._audit_set_receipt(
        body,
        ch=None,
        memory_id="m1",
        content_sha256="h",
        source_class="first_party",
        verdict="new",
        actor="sa:x",
    )
    (row,) = emitted
    return row


@pytest.mark.parametrize("sent", [[], ["memory:r1/k"]], ids=["no references", "references"])
async def test_the_memory_set_receipt_carries_the_label(
    monkeypatch: pytest.MonkeyPatch, sent: list[str]
) -> None:
    body = MemorySetInput(
        org=ORG, namespace="c", agent="a", memory_key="k", value="v", derived_from=sent or None
    )
    body._label = labels.LabelSet(
        (), (), "bot", "service_account", checked=False, unchecked_reason="derivation_required"
    )
    row = await _receipt(monkeypatch, body)
    subject = row["subject"]
    assert row["event_type"] == "memory.set"
    assert (subject["writer_rule"], subject["label_checked"]) == ("bot", False)
    assert subject["label_unchecked_reason"] == "derivation_required"
    assert subject.get("derived_from") == (sent or None)


@pytest.mark.parametrize("op", ["memory.bulk_set", "memory.import"])
async def test_a_bulk_entry_written_alone_is_audited_as_its_call(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an entry a bulk call wrote alone for its label leaves a `memory.set`
    receipt, an op its writer never called."""
    body = MemorySetInput(org=ORG, namespace="c", agent="a", memory_key="k", value="v")
    body._label = labels.LabelSet((), (), "bot", "service_account", declaration="external")
    body._audited_as = op
    row = await _receipt(monkeypatch, body)
    assert (row["event_type"], row["subject"]["declaration"]) == (op, "external")


def test_a_bulk_write_audits_its_writer_and_each_entry_not_labelled_from_reads() -> None:
    """Fails when the batch's audit row leaves out a stored entry's declaration, unchecked
    label, cited run or cited items, which the same set alone records on its receipt, or
    repeats for each entry what a label computed from the writer's reads alone says."""
    reads = labels.LabelSet((), (), "bot", "service_account")
    external = labels.LabelSet((), (), "bot", "service_account", declaration="external")
    unchecked = labels.LabelSet(
        (), (), "bot", "service_account", checked=False, unchecked_reason="derivation_required"
    )
    cited = labels.LabelSet((), (), "bot", "service_account", derived_from_run="run-1")
    got = labels.bulk_audit_fields(
        [
            ("read", reads, ()),
            ("outside", external, ()),
            ("bare", unchecked, ()),
            ("cited", cited, ()),
            ("items", reads, ["memory:r1/k"]),
        ]
    )
    plain = {
        "label_checked": True,
        "label_unchecked_reason": "",
        "declaration": "",
        "derived_from_run": "",
    }
    assert got == {
        "writer_rule": "bot",
        "writer_kind": "service_account",
        "labels": {
            "outside": {**plain, "declaration": "external"},
            "bare": {
                **plain,
                "label_checked": False,
                "label_unchecked_reason": "derivation_required",
            },
            "cited": {**plain, "derived_from_run": "run-1"},
            "items": {**plain, "derived_from": ["memory:r1/k"]},
        },
    }
    only_read = labels.bulk_audit_fields([("read", reads, ())])
    assert only_read == {"writer_rule": "bot", "writer_kind": "service_account"}
    assert labels.bulk_audit_fields([]) == {}


@pytest.mark.parametrize(
    ("written", "outcome", "rows"),
    [(True, "published", 1), (None, "draft", 1), (False, "unchanged", 0)],
)
async def test_a_stored_upsert_leaves_one_audit_row_with_its_label(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    written: bool | None,
    outcome: str,
    rows: int,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput, KnowledgeUpsertOutput
    from server.knowledge.app import writes

    emitted: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        emitted.append(row)

    async def upsert(input: Any, **_: Any) -> Any:
        return KnowledgeUpsertOutput.model_construct(written=written, outcome=outcome, revision=2)

    async def no_document(*_: Any, **__: Any) -> Any:
        return None

    world.records["tok:jti-x::"] = _reads("c")
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(writes.source_claims, "served_document", no_document)
    monkeypatch.setattr(writes.audit, "emit", emit)
    monkeypatch.setattr(writes, "writer_actor", lambda: "sa:x")
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(op=EXPERIMENTAL)),
    )
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace="c",
        source_uri="a.md",
        content="text",
        derived_from=[
            {"source_uri": "b.md", "revision": 1},
            {"namespace": "r1", "source_uri": "d.md", "revision": 1},
        ],
    )
    world.reach["r1"] = False
    out = await writes.handle_knowledge_upsert_op(body)
    assert (out.label_checked, out.label_unchecked_reason) == (True, "")
    assert len(emitted) == rows
    if rows:
        assert emitted[0]["event_type"] == "knowledge.upsert"
        assert emitted[0]["subject"] == {
            "source_uri": "a.md",
            "revision": 2,
            "writer_rule": "bot",
            "writer_kind": "service_account",
            "label_checked": True,
            "label_unchecked_reason": "",
            "declaration": "",
            "derived_from_run": "",
            "derived_from": ["knowledge:c/b.md", "knowledge:r1/d.md"],
        }


async def test_an_ingest_writes_implicit_empty_label_stands_while_no_run_read(
    world: World,
) -> None:
    """Fails when the implicit `labels: []` of an ingest write whose runs read nothing is
    refused or labelled, or is counted when computed: the op counts it once its copy is
    stored (`count_declaration`), so a write then refused counts nothing."""
    got = await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert (got.checked, got.entries, got.declaration) == (True, (), "implicit")
    assert world.counted == []
    assert labels.audit_fields(got, ())["declaration"] == "implicit"
    labels.count_declaration(INGEST.name, got)
    assert world.counted == [(INGEST.name, "implicit")]


async def test_a_write_counts_its_declared_empty_label_when_computed(world: World) -> None:
    got = await labels.label_for_write(_ctx(op=EXPERIMENTAL), labels.Declared(labels=()))
    assert (got.entries, got.declaration) == ((), "external")
    assert world.counted == [("knowledge.upsert", "external")]


async def test_an_ingest_writes_runs_reads_label_it_in_place_of_the_implicit_label(
    world: World,
) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    got = await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert (got.entries, got.declaration) == (("r1#0",), "")
    labels.count_declaration(INGEST.name, got)
    assert world.counted == []


async def test_one_call_reads_the_run_evidence_once_for_every_entry(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    declared = labels.Declared(labels=("r2",))
    with labels.one_call():
        first = await labels.label_for_write(_ctx(), declared)
        second = await labels.label_for_write(_ctx(), labels.Declared())
    assert world.read_keys.count("tok:jti-x::") == 1
    assert first.entries == ("r1#0", "r2#0") and second.entries == ("r1#0",)
    await labels.label_for_write(_ctx(), declared)
    await labels.label_for_write(_ctx(), declared)
    assert world.read_keys.count("tok:jti-x::") == 3


async def test_a_bulk_entry_answers_its_own_refusal(world: World) -> None:
    refused = await labels.entry_label(_ctx(op=EXPERIMENTAL), labels.Declared())
    assert isinstance(refused, DerivationRequiredError)
    world.fail_records = True
    with pytest.raises(DerivationPendingError):
        await labels.entry_label(_ctx(op=EXPERIMENTAL), labels.Declared(labels=()))


async def test_an_implicit_ingest_label_needs_no_build_to_store_labels(world: World) -> None:
    """While a live build does not store labelled rows, an ingest write whose runs read
    nothing is stored under its implicit `labels: []`, and one a read labels waits."""
    world.labels_ready = world.removals_ready = False
    got = await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert (got.entries, got.declaration) == ((), "implicit")
    world.records["tok:jti-x::"] = _reads("r1")
    with pytest.raises(OverloadedError) as e:
        await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert e.value.extra["reason"] == "rollout_incomplete"


async def test_a_bulk_entry_keeps_the_label_of_the_version_it_replaces(world: World) -> None:
    got = await labels.entry_label(
        _ctx(op=EXPERIMENTAL), labels.Declared(labels=()), replaced=(("r1#0",), ())
    )
    assert isinstance(got, labels.LabelSet) and got.entries == ("r1#0",)


async def test_a_bulk_entry_citing_another_orgs_run_is_refused_alone(world: World) -> None:
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    other = labels.WriteContext("other-org", "c", STABLE, None, BOT, "")
    cited = labels.Declared(derived_from_run="y0")
    assert isinstance(await labels.entry_label(_ctx(), cited), labels.LabelSet)
    assert isinstance(await labels.entry_label(other, cited), DerivationUnknownError)


async def test_a_bulk_entry_waiting_for_every_build_refuses_the_whole_call(world: World) -> None:
    world.labels_ready = False
    with pytest.raises(OverloadedError) as e:
        await labels.entry_label(_ctx(), labels.Declared(labels=("r1",)))
    assert e.value.extra["reason"] == "rollout_incomplete"


# The chain read the World fixture replaces, kept to run it over a counting store.
_READS_OF = run_reads.reads_of
_PLAN = "https://docs.example.com/plan"


class _Record:
    """A run record store that keeps each statement's keys and answers each key's rows."""

    def __init__(self, begins: dict[str, BeginRow]) -> None:
        self.begins = begins
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.statements: list[tuple[str, ...]] = []

    async def begin_of(self, org: str, key: str) -> BeginRow | None:
        self.statements.append((key,))
        return self.begins.get(key)

    async def read_level(
        self, org: str, keys: Sequence[str], limit: int, since: Any
    ) -> list[dict[str, Any]]:
        self.statements.append(tuple(keys))
        return [r for k in keys for r in self.rows.get(k, [])]

    async def incomplete_of(
        self, org: str, keys: Sequence[str], limit: int, since: Any
    ) -> set[tuple[str, str]]:
        self.statements.append(tuple(keys))
        return set()

    def read_item(self, key: str) -> None:
        self.rows[key] = [
            {
                "run_key": key,
                "kind": "item",
                "namespace": MIRROR,
                "incarnation": 0,
                "audience": "",
                "item": _PLAN,
                "reader_person": "",
                "delegator": "",
                "last_at": naive_utc_now(),
            }
        ]


@pytest.mark.parametrize(
    ("p", "run", "item_keys", "statements"),
    [
        # The run's begin row once, then a chain read of the run and one of the token run.
        pytest.param(BOT, "r1", ("run:s1", "wid:bot:sa:x"), 7, id="bot in its run"),
        pytest.param(BOT, "", ("wid:bot:sa:x",), 3, id="bot in no run"),
        pytest.param(PERSON, "r1", ("run:s1", "wid:tok:jti-p"), 4, id="person in its run"),
        pytest.param(PERSON, "", (), 0, id="person in no run"),
    ],
)
async def test_a_writes_item_reads_ride_the_statements_of_its_run_records(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    p: Any,
    run: str,
    item_keys: tuple[str, ...],
    statements: int,
) -> None:
    """The MCP session's run joins the run's chain read, and the writer identity key the
    token run's (a bot's) or the run's (a person's): a write sends as many statements
    after an item read as before one, and the records it loads hold the item for
    `item_evidence`. A person's write in no run of its own reads no record at all."""
    monkeypatch.setattr(run_reads, "reads_of", _READS_OF)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: run)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s1" if run else "")
    world.person_writes.add("c")
    store = _Record({"run:r1": BeginRow(p.family, naive_utc_now())})
    monkeypatch.setattr(run_reads, "_reads", lambda: store)
    loaded: list[RunReads] = []

    async def reads_of(org: str, key: str, **kw: Any) -> RunReads:
        loaded.append(await _READS_OF(org, key, **kw))
        return loaded[-1]

    monkeypatch.setattr(run_reads, "reads_of", reads_of)
    auth = AuthInfo(
        p.subject, ORG, ("c",), (Role.WRITER,), token_id=p.token_id, is_service_account=p is BOT
    )
    ctx = labels.WriteContext(ORG, "c", STABLE, auth, p, "")
    declared = labels.Declared(labels=())
    await labels.label_for_write(ctx, declared)
    before = list(store.statements)
    for key in item_keys:
        store.read_item(key)
    store.statements.clear()
    run_reads._families.clear()
    loaded.clear()
    await labels.label_for_write(ctx, declared)
    assert len(store.statements) == len(before) == statements
    read = {k for keys in store.statements for k in keys}
    assert set(item_keys) <= read
    by_key = {r.run_key: r for r in loaded}
    evidence = await labels.item_evidence(
        ctx, by_key.get("run:r1", labels._NO_READS), by_key.get("tok:jti-x::", labels._NO_READS)
    )
    assert sorted(e.key for e in evidence.entries) == sorted(item_keys)
    assert all(e.item == ItemRef(MIRROR, _PLAN) for e in evidence.entries)


def _read_row(key: str, namespace: str) -> dict[str, Any]:
    return {
        "run_key": key,
        "kind": "read",
        "namespace": namespace,
        "incarnation": 0,
        "audience": "",
    }


async def test_a_bots_run_that_read_nothing_is_labelled_from_its_token_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP session's run, read beside the write's run, adds its reads to the run's
    entries but does not make the run recorded: a bot's write in a begun run that read
    nothing is labelled from its token run, which holds every read of the token, so what
    it read outside the session is kept."""
    monkeypatch.setattr(run_reads, "reads_of", _READS_OF)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s1")
    store = _Record({"run:r1": BeginRow(BOT.family, naive_utc_now())})
    store.rows["run:s1"] = [_read_row("run:s1", "public")]
    store.rows["tok:jti-x::"] = [_read_row("tok:jti-x::", n) for n in ("public", "secret")]
    monkeypatch.setattr(run_reads, "_reads", lambda: store)
    assert (await _label()).entries == ("public#0", "secret#0")

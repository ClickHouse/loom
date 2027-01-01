"""Where a labelled write's rows land and what they carry: a label that names a namespace
stores the memory version row, its search document and its chunks, and a document with its
chunks, under the target's derived shadow with every label column; a write with only
removals stays in the target with them; a document stored apart is judged by its target.
The version a labelled write is served under the target keeps its lock, writer and
precondition. A labelled write retires the rows of its own set alone and flags none, and
its label state is stored only right before its row."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import ch as ch_module
from server.core import diagnostics, label_scope
from server.core.errors import ValidationError
from server.knowledge.api.models_anchors import DerivedFromIn
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import writes as knowledge_writes
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import labels
from server.memory.app import write as memory_write
from server.memory.app.set_commit import _SetWrite
from server.memory.app.write import _set_build_memory_row
from server.memory.app.write_notes import Noted
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from server.memory.domain.labels import LabelSet, Pair
from server.memory.store import apart_turns, search_document_row
from tests.unit.memory_store import MemoryStore, wire_memory_store

NOW = datetime(2026, 1, 2, 3, 4, 5)
LABELLED = LabelSet(("r1#0", "r2#3"), ("e1#0:everyone",), "bot", "agent", derived_from_run="X")
REMOVALS_ONLY = LabelSet((), ("e1#0:everyone",), "bot", "agent")
HEAD = tuple(label_scope.HEAD_COLUMNS)
DEPENDENT = tuple(label_scope.DEPENDENT_COLUMNS)


def _memory_row(label: LabelSet | None) -> dict[str, Any]:
    body = MemorySetInput(org="acme", namespace="c", agent="a", memory_key="k", value="the value")
    body._label = label
    w = _SetWrite(
        input=body,
        version=7,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value='"the value"',
        label=label,
    )
    _set_build_memory_row(w)
    assert w.stored_apart is (label is not None and bool(label.entries))
    return w.memory_row


def _columns(row: Any, columns: tuple[str, ...]) -> dict[str, Any]:
    return {c: row[c] for c in columns}


def test_a_labelled_memory_set_stores_its_rows_in_the_shadow() -> None:
    row = _memory_row(LABELLED)
    assert row["namespace"] == "c~derived"
    assert _columns(row, HEAD) == labels.label_columns(LABELLED)
    assert row["input_namespaces"] == ["r1#0", "r2#3"]
    assert row["derived_from_run"] == "X" and row["label_set_id"] == LABELLED.label_set_id
    document = search_document_row(
        row, embedding_model="m", embedding=[0.0, 1.0], key_embedding=[], key_text="", excerpt="e"
    )
    assert document["namespace"] == "c~derived"
    assert _columns(document, DEPENDENT) == _columns(row, DEPENDENT)


def test_a_write_whose_label_only_removes_stays_in_the_target_with_its_removals() -> None:
    row = _memory_row(REMOVALS_ONLY)
    assert row["namespace"] == "c"
    assert (row["label_set_id"], row["reach_removed"]) == (0, ["e1#0:everyone"])


def test_a_write_without_a_computed_label_is_stored_as_before() -> None:
    row = _memory_row(None)
    assert row["namespace"] == "c"
    assert _columns(row, HEAD) == label_scope.head_defaults()


def test_a_touch_or_tombstone_of_a_shadow_row_keeps_its_columns() -> None:
    from server.memory.store import build_memory_version_row
    from server.memory.store.rows import _hydrate

    stored = _hydrate({**_memory_row(LABELLED), "value": "the value", "tags": []})
    for change in ({"recall_count": 3}, {"tombstoned_at": NOW}):
        row = build_memory_version_row(stored, **change)
        assert row["namespace"] == "c~derived"
        assert _columns(row, HEAD) == labels.label_columns(LABELLED)


def test_a_labelled_document_and_its_chunks_carry_the_label() -> None:
    doc = documents_repo.build_document_row(
        prior=None,
        org="acme",
        namespace="c~derived",
        source_uri="a.md",
        content="text",
        version=1,
        **labels.label_columns(LABELLED),
    )
    assert _columns(doc, HEAD) == labels.label_columns(LABELLED)
    (chunk,) = chunks_repo.build_chunk_rows(
        org="acme",
        namespace="c~derived",
        source_uri="a.md",
        title="T",
        chunks=[Chunk(idx=0, text="text")],
        contexts=[""],
        embeddings=[[0.0, 1.0]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=2,
        now=NOW,
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": ""},
        head=doc,
    )
    assert chunk["namespace"] == "c~derived"
    assert _columns(chunk, DEPENDENT) == _columns(doc, DEPENDENT)


def test_a_labelled_upsert_is_addressed_to_the_shadow_and_its_sources_to_the_target() -> None:
    body = KnowledgeUpsertInput(
        org="acme",
        namespace="c",
        source_uri="a.md",
        content="text",
        derived_from=[
            DerivedFromIn(source_uri="b.md", revision=1),
            DerivedFromIn(namespace="r1", source_uri="x", revision=2),
        ],
    )
    apart = knowledge_writes._apart(body, LABELLED)
    assert apart.namespace == "c~derived"
    assert [(s.namespace, s.source_uri) for s in apart.derived_from or ()] == [
        ("c", "b.md"),
        ("r1", "x"),
    ]
    with pytest.raises(ValidationError):
        knowledge_writes._apart(body.model_copy(update={"replaces": ["old.md"]}), LABELLED)


def test_a_document_in_a_shadow_is_admitted_by_its_targets_suites() -> None:
    admission = DocumentAdmission("acme", "c", passed=frozenset({("a.md", "h")}))
    row = {"org": "acme", "namespace": "c~derived", "source_uri": "a.md", "content_sha256": "h"}
    assert admission.admits(row)
    assert not admission.admits({**row, "namespace": "d~derived"})


# --- a document at an address the caller is not served --------------------------------

OTHER = LabelSet(("r9#0",), (), "bot", "agent")


def _body(label: LabelSet | None, **kw: Any) -> MemorySetInput:
    body = MemorySetInput(
        **{"org": "acme", "namespace": "c", "agent": "a", "memory_key": "k", "value": "v", **kw}
    )
    body._label = label
    return body


def _write_of(computed: LabelSet | None, stored: LabelSet | None) -> _SetWrite:
    """The write of a body whose label is `computed` (None: none) and whose row stores
    `stored`, the computed label with the served version's added."""
    return _SetWrite(
        input=_body(computed),
        version=7,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value='"v"',
        label=stored,
    )


# The caller's scope of `c`: it reads LABELLED in the shadow, whose sets its loader read.
SCOPE = label_scope.LabelScope(
    targets=("c",),
    shadows={"c~derived": (LABELLED.label_set_id,)},
    loaded={"c~derived": frozenset({LABELLED.label_set_id, OTHER.label_set_id})},
)


def _head(label: LabelSet) -> Any:
    return SimpleNamespace(org="acme", namespace="c~derived", label_set_id=label.label_set_id)


async def test_a_document_the_scope_does_not_admit_is_decided_over_as_none() -> None:
    own, other = _head(LABELLED), _head(OTHER)
    assert await knowledge_writes.seen_head(own, SCOPE) is own
    assert await knowledge_writes.seen_head(other, SCOPE) is None
    # A write that carries no scope (an in-process writer) decides over the head as read.
    assert await knowledge_writes.seen_head(other, None) is other


# --- what a write is judged beside --------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "peers"), [(None, 0), (REMOVALS_ONLY, 0), (OTHER, 0), (LABELLED, 1)]
)
async def test_a_write_meets_a_near_identical_shadow_row_only_of_its_own_set(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None, peers: int
) -> None:
    """The conflict gate's peers: the only near-identical row of `c` is stored apart under
    `LABELLED`, so an unlabelled write (or one of another set) meets no peer and stores its
    own row in `c`; a write of that set meets it."""
    from server.memory.app import conflicts
    from server.memory.app.set_commit import _label_set_id
    from server.memory.domain.fact_scope import EVERYWHERE_KEY

    shadow_row = {"namespace": "c~derived", "label_set_id": LABELLED.label_set_id}
    read = label_scope.LabelScope(
        targets=("c",),
        shadows={"c~derived": (LABELLED.label_set_id, OTHER.label_set_id)},
    )
    ident = {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "near"}

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return read

    async def candidates(ch: Any, params: Any, in_scope: str, k: int, **kw: Any) -> list[Any]:
        return [{**ident, "dist": 0.0}] if label_scope.admits(shadow_row, kw["label"]) else []

    async def method(org: str, namespace: str) -> Any:
        return "exact"

    class Rows:
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            return [{**ident, "memory_id": "m1", "value": "v", "pinned": 0, "scope_tags": []}]

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(conflicts, "peer_candidates", candidates)
    monkeypatch.setattr(conflicts, "_serving_method", method)
    params = {"org": "acme", "ns": "c", "mt": "semantic", "self_key": "k", "max_dist": 0.2}
    rows = await conflicts.nearest_peer_rows(
        Rows(),
        params,
        write_scope=EVERYWHERE_KEY,
        label_set_id=_label_set_id(_write_of(label, label)),
    )
    assert len(rows) == peers


async def test_an_upsert_stores_its_label_state_only_once_judged_and_prepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal leaves no label state: `replaces` is refused before anything is written,
    and the label set and removals are stored by the prepared write, before its rows."""
    recorded: list[str] = []

    async def label_for_write(ctx: Any, declared: Any, **kw: Any) -> LabelSet:
        return LABELLED

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        recorded.append(target)

    async def no_pair(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(served=None, hidden=(), live=())

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(targets))

    async def upsert(body: KnowledgeUpsertInput, **kw: Any) -> Any:
        assert recorded == []  # nothing stored before the write is judged
        await kw["before_store"]()
        raise RuntimeError("stop after the label state")

    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(knowledge_writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(knowledge_writes.source_claims, "document_pair", no_pair)
    monkeypatch.setattr(label_scope, "scope", scope)
    body = KnowledgeUpsertInput(org="acme", namespace="c", source_uri="a.md", content="t")
    with pytest.raises(ValidationError):
        await knowledge_writes.handle_knowledge_upsert_op(
            body.model_copy(update={"replaces": ["old.md"]})
        )
    assert recorded == []
    with pytest.raises(RuntimeError, match="stop"):
        await knowledge_writes.handle_knowledge_upsert_op(body)
    assert recorded == ["c"]


@pytest.mark.parametrize(("label", "linked"), [(None, True), (LABELLED, False)])
async def test_a_labelled_write_that_merges_into_a_target_row_adds_nothing_to_it(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None, linked: bool
) -> None:
    """A restatement within one run: the writer's own row of `c` holds the value, and the
    second write is labelled. Its merge links none of its relations to the row and adds no
    evidence to it, and its answer says the relations were not linked."""
    import server.memory.store as memory_repo
    from server.memory.api.models_common import UNLINKED_APART
    from server.memory.app import conflicts, set_commit

    mine = SimpleNamespace(
        memory_id="m1",
        memory_key="k",
        value="v",
        agent="a",
        user_id="-",
        session_id="-",
        valid_at=None,
        model_dump=lambda: {"memory_id": "m1", "namespace": "c"},
    )
    projected: list[Any] = []
    reinforced: list[str] = []

    async def get_by_id(*a: Any, **k: Any) -> Any:
        return mine

    async def project(row: Any, value: Any, relations: Any, **k: Any) -> None:
        projected.append(row["namespace"])

    async def reinforce(ident: Any, peer_id: str, **k: Any) -> None:
        reinforced.append(peer_id)

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(conflicts, "auto_reinforce_peer", reinforce)
    monkeypatch.setattr(set_commit, "record_drop", lambda *a, **k: None)
    monkeypatch.setattr(set_commit, "_peer_in_read_scope", lambda peer: True)
    monkeypatch.setattr(set_commit, "project_stated_relations", project)
    body = _body(label, relations=[("team", "owns", "billing")])
    w = SimpleNamespace(
        input=body,
        retyped_from="",
        version=1,
        new_sha="h",
        memory_id="new",
        stored_apart=label is not None,
        noted=Noted([], None),
    )
    result = SimpleNamespace(existing_memory_id="m1", merge_scope="", peers=[], refines=[])
    out = await set_commit._set_merge(w, None, None, result, [])  # type: ignore[arg-type]
    assert out.conflict_verdict == "merge"
    assert (projected, reinforced) == ((["c"], ["m1"]) if linked else ([], []))
    assert (UNLINKED_APART in out.next) is not linked


async def test_a_labelled_set_the_review_rule_would_hold_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No reviewer of `c` may read what a labelled write came from, and its row would be
    stored apart from them: one the rule would hold, or one that sends `proposed`, is
    refused 403 `review_required`. A write whose label only removes is stored in `c` and
    held as a proposal under the rule, and a labelled write without `proposed` to a
    namespace with no review rule is neither held nor refused."""
    from server.core.errors import AuthInsufficientError
    from server.memory.domain import review_policy
    from server.memory.store import review_gate

    rules = {"c": review_policy.INDEPENDENT}

    async def read(_ch: Any, org: str, namespaces: Any) -> dict[str, Any]:
        return {n: review_policy.NamespaceRules(rules.get(n, "")) for n in namespaces}

    monkeypatch.setattr(review_gate, "_writer", lambda: "sa:bot")
    monkeypatch.setattr(review_gate, "read", read)

    def w(label: LabelSet | None, **kw: Any) -> Any:
        return SimpleNamespace(input=_body(label, **kw), existing=None, restated=False, label=label)

    for refused in (w(LABELLED), w(LABELLED, proposed=True)):
        with pytest.raises(AuthInsufficientError) as e:
            await memory_write._review_outcome(refused, None)
        assert e.value.extra["reason"] == "review_required"
        assert e.value.message == review_policy.HELD_APART
        assert "Keep the draft private" in e.value.message
        assert "without proposed" not in e.value.message
    held = w(REMOVALS_ONLY)
    assert await memory_write._review_outcome(held, None) == review_policy.INDEPENDENT
    assert held.input.proposed is True
    rules.clear()
    free = w(LABELLED)
    assert await memory_write._review_outcome(free, None) == ""
    assert free.input.proposed is False


# --- the version a labelled write is served under the target ----------------------------


def _target_head(**kw: Any) -> Any:
    """A live head of `c` under the key, with `kw` its lock, pin or writer."""
    import server.memory.store as memory_repo

    return memory_repo.MemoryRow(
        **{
            "memory_id": "m-target",
            "org": "acme",
            "namespace": "c",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "k",
            "memory_type": "semantic",
            "value": "ours",
            "confidence": 1.0,
            "created_at": NOW,
            "version": 1,
            "expires_at": None,
            "pinned": False,
            "status": "active",
            **kw,
        }
    )


@contextmanager
def _as_code_member(subject: str) -> Iterator[None]:
    """A request the member rule admitted, signed in as `subject`."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.app import member_writes
    from server.operations.base import Role

    admitted = member_writes._member_write.set(True)
    set_current_auth(
        AuthInfo(
            subject=subject,
            org="acme",
            namespaces=("c",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(None)
        member_writes._member_write.reset(admitted)


def _over_target(monkeypatch: pytest.MonkeyPatch, row: Any) -> None:
    """A memory.set pass up to its guards, with `row` the key's head in `c`, served to the
    caller, and none in its shadow."""
    import server.memory.store as memory_repo
    from server.memory.app import conflicts

    async def live_heads_of_key(identity: Any, key: str, **kw: Any) -> list[Any]:
        return [row]

    async def resolved(input: MemorySetInput) -> Any:
        return input, input.memory_type, ""

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "live_heads_of_key", live_heads_of_key)
    monkeypatch.setattr(memory_write, "_set_resolve_type", resolved)
    monkeypatch.setattr(memory_write, "_key_holder", nothing)
    monkeypatch.setattr(memory_write.org_quota, "refuse", nothing)
    monkeypatch.setattr(memory_write, "request_scope", lambda: None)
    monkeypatch.setattr(memory_write, "get_client", lambda: None)
    monkeypatch.setattr(memory_write.pg, "enabled", lambda: False)
    monkeypatch.setattr(conflicts, "start_write_config", lambda *a: None)


async def test_a_labelled_write_over_a_read_only_key_of_its_target_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key has one current version across both names: a labelled write stored apart
    changes the value of the target's head its caller is served, so a read-only lock on it
    refuses the write before anything is embedded."""
    _over_target(monkeypatch, _target_head(lock_mode="read_only"))
    with pytest.raises(HTTPException) as refused:
        await memory_write._memory_set_once(_body(LABELLED))
    assert refused.value.status_code == 423


async def test_a_labelled_write_over_a_code_members_key_of_its_target_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A code-namespace member stores apart only over a head of the target they wrote."""
    _over_target(monkeypatch, _target_head(actor="human:ana"))
    with _as_code_member("bob"), pytest.raises(HTTPException) as refused:
        await memory_write._memory_set_once(_body(LABELLED))
    assert refused.value.status_code == 403


@pytest.mark.parametrize("label", [LABELLED, None])
async def test_a_create_only_write_over_a_live_key_of_its_target_is_refused(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None
) -> None:
    """`absent` fails over the target's live head the caller is served for a labelled write
    as it does unlabelled, with the head's hash."""
    target = _target_head()
    _over_target(monkeypatch, target)

    async def unset(*_: Any, **__: Any) -> None:
        return None

    async def decided(w: _SetWrite, *_: Any, **__: Any) -> None:
        await memory_write._set_check_if_match(w)

    monkeypatch.setattr(memory_write, "_set_expiry", unset)
    monkeypatch.setattr(memory_write, "_evidence_class", unset)
    monkeypatch.setattr(memory_write, "_review_outcome", unset)
    monkeypatch.setattr(memory_write, "_set_decided", decided)
    with pytest.raises(HTTPException) as refused:
        await memory_write._memory_set_once(_body(label, if_match_sha256="absent"))
    assert refused.value.status_code == 409
    assert refused.value.detail["current_sha256"] == memory_write.served_sha256(target)


@pytest.mark.parametrize("own", [True, False])
async def test_a_held_document_the_caller_is_not_served_keeps_its_source_tags(
    monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """The hold check covers the document at the address, whichever set wrote it. Over one
    the request's label scope admits, it reads the heads and words a refusal for the
    caller; over one it does not admit, the target's held set decides from that
    document's own tags, with no read of the heads, so no statement depends on the tags
    that document carries."""
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    checked: list[tuple[Any, Any]] = []
    sets_read: list[str] = []

    async def kept(org: str, namespace: str, writes: Any, **kw: Any) -> None:
        checked.append((writes["a.md"][0], kw.get("caller_is_admin")))

    async def held_set(org: str, namespace: str) -> HeldSet:
        sets_read.append(namespace)
        return HeldSet({"other": (1,)}, {})

    monkeypatch.setattr(legal_holds, "assert_tags_kept", kept)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    body = KnowledgeUpsertInput(org="acme", namespace="c~derived", source_uri="a.md", content="t")
    stored = SimpleNamespace(
        label_set_id=OTHER.label_set_id, tags=["source:crm"], source_uri="a.md"
    )
    await knowledge_writes._holds_kept(body, stored, stored if own else None)
    assert (checked, sets_read) == (([(stored, None)], []) if own else ([], ["c"]))


@pytest.mark.parametrize("own", [True, False])
async def test_a_held_tag_dropped_from_a_document_the_caller_is_not_served_answers_row_key_held(
    monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """Fails when a write that drops a held source tag of a document its label scope does
    not admit answers 423 `LEGAL_HOLD`, which says a hold keeps a document there: it
    answers 422 `row_key_held`, the one answer for a version at the address the caller
    does not read and the write may not land on, held or kept. The refusal over a
    document the caller is served stays the hold's. A write that keeps the tag is not
    refused."""
    from server.core.errors import LegalHoldError, LoomServerError
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    refusal = LegalHoldError("held", namespace="c", source_uri="a.md", held=["a.md"])

    async def held(*_: Any, **__: Any) -> None:
        raise refusal

    async def held_set(org: str, namespace: str) -> HeldSet:
        return HeldSet({"crm": (1,)}, {})

    monkeypatch.setattr(legal_holds, "assert_tags_kept", held)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    stored = SimpleNamespace(
        label_set_id=OTHER.label_set_id, tags=["source:crm"], source_uri="a.md"
    )

    def body(*tags: str) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org="acme", namespace="c~derived", source_uri="a.md", content="t", tags=list(tags)
        )

    with pytest.raises(LoomServerError) as raised:
        await knowledge_writes._holds_kept(body(), stored, stored if own else None)
    if own:
        assert raised.value is refusal
    else:
        assert isinstance(raised.value, ValidationError)
        assert raised.value.to_detail() == {
            "code": "VALIDATION_FAILED",
            "message": labels.DOCUMENT_ROW_KEY_HELD_TEXT,
            "reason": "row_key_held",
        }
        await knowledge_writes._holds_kept(body("source:crm"), stored, None)


async def test_an_upsert_over_a_document_it_is_not_served_counts_none_of_its_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reply's `chunks_superseded` counts the live chunks of the document its caller is
    served at the address: those of one its label scope does not admit are no answer of
    it."""

    async def count(*_: Any, **__: Any) -> int:
        return 3

    monkeypatch.setattr(chunks_repo, "count_active_for_doc", count)
    monkeypatch.setattr(knowledge_writes, "PreparedText", SimpleNamespace)
    body = KnowledgeUpsertInput(org="acme", namespace="c~derived", source_uri="a.md", content="t")

    async def superseded(label: LabelSet) -> int:
        p = SimpleNamespace(text=object(), prior=_head(label), moved_away=False)
        _, n = await knowledge_writes._prior_counts(body, p, False, SCOPE)  # type: ignore[arg-type]
        return n

    assert await superseded(OTHER) == 0
    assert await superseded(LABELLED) == 3


# --- the rows a labelled write disputes ---------------------------------------------------


def _peer(memory_id: str, namespace: str) -> ConflictPeer:
    return ConflictPeer(
        memory_id=memory_id,
        memory_key=f"key-{memory_id}",
        similarity=0.9,
        pinned=False,
        canonical=memory_id,
        namespace=namespace,
    )


MINE, THEIRS = _peer("m1", "c~derived"), _peer("m2", "c")


def test_a_labelled_write_retires_rows_of_its_own_set_alone_and_flags_none() -> None:
    """A write stored apart retires the rows stored beside it that it refines, of its own
    label set, never the target's: their retirement would show a reader of the target alone
    a change made from what it may not read. With none of its own left, the write is clear.
    A `conflict` is clear and flags no row, since no operation settles a pair stored in a
    shadow and the conflict resolver judges none."""
    from server.memory.app.set_commit import _within_shadow

    refines = ConflictResult(verdict="refines", peers=[MINE, THEIRS], refined_peers=[MINE, THEIRS])
    kept = _within_shadow(refines, "c~derived")
    assert (kept.verdict, kept.peers, kept.refined_peers) == ("refines", [MINE], [MINE])
    for result in (
        ConflictResult(verdict="refines", peers=[THEIRS], refined_peers=[THEIRS]),
        ConflictResult(verdict="conflict", peers=[MINE, THEIRS]),
    ):
        cleared = _within_shadow(result, "c~derived")
        assert (cleared.verdict, cleared.peers, cleared.refined_peers) == ("clear", [], [])
    merge = ConflictResult(verdict="merge", peers=[THEIRS], existing_memory_id="m2")
    assert _within_shadow(merge, "c~derived") is merge


async def _land_labelled(
    monkeypatch: pytest.MonkeyPatch, judged: ConflictResult, computed: LabelSet | None = LABELLED
) -> Any:
    """A memory.set whose row stores `LABELLED`, of a body whose computed label is
    `computed`, that the conflict check judges `judged` among the rows of `LABELLED`,
    through its verdict and its write, ClickHouse-only: the verdict it answers before the
    write (`verdict`, `peers`) and once its row landed (`landed`), the flags it asked for
    (`marked`: namespace, peer ids), where it asked whether the row is owed the resolver
    (`owed_in`), and the write (`w`)."""
    from server.memory.app import conflicts, set_commit

    async def check(**kw: Any) -> ConflictResult:
        assert kw["label_set_id"] == LABELLED.label_set_id
        return judged

    async def config() -> Any:
        return SimpleNamespace(check_kwargs=dict, policy="")

    run = SimpleNamespace(marked=[], owed_in=[])

    async def mark(*, new_memory_id: str, peer_ids: list[str], namespace: str, **_: Any) -> str:
        run.marked.append((namespace, peer_ids))
        return "conflict"

    async def owed(result: ConflictResult, *, namespace: str, **_: Any) -> None:
        run.owed_in.append(namespace)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(set_commit.pg, "enabled", lambda: False)
    monkeypatch.setattr(set_commit, "_peer_in_read_scope", lambda peer: True)
    monkeypatch.setattr(set_commit, "_lift_before_insert", nothing)
    monkeypatch.setattr(set_commit, "_insert_row_and_vector", nothing)
    monkeypatch.setattr(set_commit.after_write, "index_late_rows", lambda *a, **k: None)
    monkeypatch.setattr(conflicts, "check_on_commit", check)
    monkeypatch.setattr(conflicts, "same_key_mark", owed)
    monkeypatch.setattr(conflicts, "mark_peers_conflicted", mark)
    run.w = _write_of(computed, LABELLED)
    memory_write._set_build_memory_row(run.w)
    run.w.embedder = SimpleNamespace(model_name="m")
    run.w.excerpt, run.w.embedding = "v", [0.0, 1.0]
    run.w.key_embedding, run.w.key_text = [0.0, 0.0], ""
    cfg, run.verdict, run.peers, dry = await set_commit._set_conflict_verdict(run.w, config())
    assert dry is None
    run.landed = await set_commit._set_dual_write(run.w, None, cfg, run.verdict)
    return run


@pytest.mark.parametrize("computed", [OTHER, None], ids=["another-set", "none"])
async def test_a_write_is_checked_against_the_rows_of_the_label_its_row_stores(
    monkeypatch: pytest.MonkeyPatch, computed: LabelSet | None
) -> None:
    """Fails when the conflict check takes a write's peers by the label it computed while
    its row stores another, the computed label with the served version's added: a write of
    one set over the caller's row of another would retire the computed set's rows with a
    row of the stored one, which other readers read, and one that computed none and keeps
    the served version's label would meet no row of the set it is stored with."""
    from server.memory.app import conflicts, set_commit

    peers_of: list[int] = []

    async def peer_rows(**kw: Any) -> list[Any]:
        peers_of.append(kw["label_set_id"])
        return []

    async def distance(*_: Any) -> float:
        return 0.2

    run = await _land_labelled(monkeypatch, ConflictResult(verdict="clear", peers=[]), computed)
    assert run.landed.verdict == "clear" and run.w.stored_in == "c~derived"
    # Under Postgres the peers are read before the check, by the same label set.
    monkeypatch.setattr(set_commit.pg, "enabled", lambda: True)
    monkeypatch.setattr(conflicts, "peer_rows", peer_rows)
    monkeypatch.setattr(conflicts, "peer_distance", distance)
    # A policy other than `append_only`, which reads no peer.
    config = SimpleNamespace(policy="manual", check_kwargs=dict)
    assert await set_commit._pg_peer_rows(run.w, config) == "manual"
    assert peers_of == [LABELLED.label_set_id]


async def test_two_contradicting_writes_of_one_label_set_flag_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second of two contradicting writes of one label set meets the first in the
    shadow, and a row of the target too: the write is clear, names neither and flags
    neither, so no pair waits in the shadow for a settlement no operation makes."""
    run = await _land_labelled(
        monkeypatch, ConflictResult(verdict="conflict", peers=[MINE, THEIRS])
    )
    assert (run.verdict.verdict, run.peers) == ("clear", [])
    assert run.landed.verdict == "clear" and run.marked == []
    # Whether the row is owed the resolver is asked where it is stored.
    assert run.owed_in == ["c~derived"]


async def test_a_row_of_its_own_set_that_outranks_the_write_stays_live_and_unflagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled write refines a row of its own set whose standing is above its own: the
    retirement in the shadow leaves that row live (`apply_refines`), no row is flagged, and
    the write is clear, not a conflict that no operation settles."""
    from server.memory.app import conflicts

    refined_in: list[str] = []

    async def apply_refines(
        *, namespace: str, refined_peers: list[ConflictPeer], refused: list[str], **_: Any
    ) -> int:
        refined_in.append(namespace)
        refused.extend(p.memory_id for p in refined_peers)  # each outranks the write
        return 0

    monkeypatch.setattr(conflicts, "apply_refines", apply_refines)
    judged = ConflictResult(verdict="refines", peers=[MINE, THEIRS], refined_peers=[MINE, THEIRS])
    run = await _land_labelled(monkeypatch, judged)
    assert (run.verdict.verdict, run.verdict.refined_peers) == ("refines", [MINE])
    assert refined_in == ["c~derived"]
    assert (run.landed.verdict, run.landed.peers) == ("clear", [])
    assert run.marked == [] and run.w.flagged == set()


async def test_a_postgres_verdict_of_a_write_stored_apart_captures_the_shadow_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shadow rows of the write's own label set are its peers too: the generations its
    verdict is reached at are the target's and the shadow's, so the commit sees what either
    committed since. A write stored in its target captures the target's alone."""
    from server.memory.app import pg_admission
    from server.memory.store import pg_memory

    async def capture(org: str, namespace: str) -> dict[tuple[str, str], int]:
        return {(org, namespace): len(namespace)}

    monkeypatch.setattr(pg_admission, "capture", capture)
    policy = dict.fromkeys(pg_memory.policy_scopes("acme"), 3)
    for label, captured in (
        (LABELLED, {("acme", "c"): 1, ("acme", "c~derived"): 9}),
        (None, {("acme", "c"): 1}),
    ):
        w = _SetWrite(
            input=_body(label),
            version=7,
            retyped_from="",
            existing=None,
            expires_at=None,
            serialized_value='"v"',
            policy=policy,
            label=label,
        )
        memory_write._set_build_memory_row(w)
        assert await memory_write._verdict_generations(w) == {**captured, **policy}


# --- the key lock and the label state of a memory write -----------------------------------


@pytest.mark.parametrize("label", [LABELLED, None])
@pytest.mark.parametrize("conditional", [False, True])
async def test_a_pin_or_conditional_write_locks_the_key_by_its_target(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None, conditional: bool
) -> None:
    """A key has one current version across its target and shadow, so a pin or a
    conditional write takes one lock named by the namespace it was sent to, whichever name
    its row lands in: an unpin or a retirement of the key's version under either name
    takes the same lock, so the two exclude each other."""
    from contextlib import asynccontextmanager

    from server.memory.store import key_write_lock

    taken: list[str] = []

    @asynccontextmanager
    async def lock(org: str, namespace: str, *a: Any, **kw: Any) -> Any:
        taken.append(namespace)
        yield

    async def phases(input: MemorySetInput) -> str:
        return "stored"

    monkeypatch.setattr(key_write_lock, "key_lock_for", lock)
    monkeypatch.setattr(key_write_lock, "key_write_locks", SimpleNamespace(hold=lock))
    monkeypatch.setattr(memory_write, "_memory_set_phases", phases)
    sent = {"if_match_sha256": "absent"} if conditional else {"pinned": True}
    assert await memory_write._handle_memory_set(_body(label, **sent)) == "stored"
    assert taken == ["c"]


async def test_a_memory_set_stores_its_label_state_only_right_before_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write refused before its row leaves no label set or removal entry; the state is
    stored by the write about to store its row, and never by a dry run."""
    recorded: list[str] = []

    async def label_for_write(ctx: Any, declared: Any, **kw: Any) -> LabelSet:
        return LABELLED

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        recorded.append(target)

    async def refused(input: MemorySetInput, **kw: Any) -> Any:
        raise ValidationError("refused before the row")

    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(memory_write, "handle_memory_set", refused)
    with pytest.raises(ValidationError):
        await memory_write.handle_memory_set_op(_body(None))
    assert recorded == []

    def write(label: LabelSet | None, **kw: Any) -> Any:
        body = _body(label, **kw)
        return SimpleNamespace(
            input=body, label=label, pair=None, existing=None, head=None, memory_row={}
        )

    await memory_write._store_label_state(write(LABELLED, dry_run=True))
    await memory_write._store_label_state(write(None))
    assert recorded == []
    await memory_write._store_label_state(write(LABELLED))
    assert recorded == ["c"]


# --- memory.set's passes over the in-process store ---------------------------------------


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryStore, list[str]]:
    """memory.set over the in-process `loom.memory`, ClickHouse-only, and what it stores in
    order: `label state` for each `labels.record_write`, then each table it inserts into.
    The blacklist holds one pattern, `secret`, for `c`, and no label set carries items."""
    store, events = MemoryStore(), []
    wire_memory_store(monkeypatch, store)
    monkeypatch.setattr(memory_write.pg, "enabled", lambda: False)
    store.blacklist.append(
        {
            "pattern_id": "p1",
            "org": "acme",
            "namespace": "c",
            "pattern": "secret",
            "pattern_type": "substring",
            "scope": "namespace",
            "reason": "no secrets",
            "created_at": NOW,
            "tombstoned_at": None,
        }
    )
    insert = store.insert

    def inserted(table: str, rows: list[dict[str, Any]]) -> None:
        events.append(table.removeprefix("loom."))
        insert(table, rows)

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        events.append("label state")

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()

    monkeypatch.setattr(store, "insert", inserted)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "items_of_set", no_items)
    return store, events


def _shadow_head(store: MemoryStore) -> dict[str, Any]:
    head = store.head(memory_key="k", namespace="c~derived")
    assert head is not None
    return head


@pytest.mark.parametrize("memory_type", ["semantic", "episodic"])
async def test_a_labelled_set_stores_its_label_state_before_its_row(
    stored: tuple[MemoryStore, list[str]], memory_type: str
) -> None:
    """The embedded path and the plain one (a type no search reads) each store the label
    set and removal entries before any row: a row is never stored without them."""
    store, events = stored
    await memory_write.handle_memory_set(_body(LABELLED, memory_type=memory_type, classify=False))
    assert events[0] == "label state" and events.count("label state") == 1
    assert "memory" in events
    assert ("memory_embeddings" in events) is (memory_type == "semantic")
    assert _shadow_head(store)["label_set_id"] == LABELLED.label_set_id


async def _deleted_kept_head(store: MemoryStore) -> str:
    """A key that holds a shared version in `c`, Alice's, and her kept version in the shadow
    under the same id, which she deleted; that id."""
    await memory_write.handle_memory_set(_body(None, user_id="alice", classify=False))
    shared = store.head(memory_key="k", namespace="c")
    assert shared is not None
    kept = {
        **shared,
        "namespace": "c~derived",
        "version": int(shared["version"]) + 1,
        "input_namespaces": ["r1#0", label_scope.kept_entry("alice")],
        "label_set_id": OTHER.label_set_id,
        "tombstoned_at": NOW,
    }
    store.insert("loom.memory", [kept])
    return str(shared["memory_id"])


async def test_a_labelled_set_over_a_deleted_kept_head_retires_its_links_around_its_row(
    stored: tuple[MemoryStore, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key holds a shared version in `c` and Alice's kept version in the shadow under the
    same id, which she deleted. Her labelled write, served the shared version, lands in the
    shadow on the deleted head under that id without the kept entry, so memory.set retires
    the id's links to the turns stored beside the kept version
    (`labels.retire_narrowed_links`) right before its row and again once it is in. Fails
    when only the version the write is served is checked, which is in `c`."""
    store, events = stored
    memory_id = await _deleted_kept_head(store)
    events.clear()
    retired: list[tuple[str, ...]] = []

    async def retire(org: str, shadow: str, rows: list[Any], **kw: Any) -> None:
        events.append("retire")
        for key, mid in rows:
            retired.append(
                (org, shadow, key, mid, diagnostics.codes_only(), ch_module._op_named_var.get())
            )

    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    await memory_write.handle_memory_set(
        _body(LABELLED, user_id="alice", value="w", per_item_outcome="labelled", classify=False)
    )
    row = _shadow_head(store)
    assert (str(row["memory_id"]), row["tombstoned_at"]) == (memory_id, None)
    assert "user:alice#kept" not in row["input_namespaces"]
    # Over a version the write is not served: as private work under the op's name, so the
    # request's counted work does not tell the version is there.
    assert retired == [("acme", "c~derived", "k", memory_id, True, True)] * 2
    assert events[0] == "retire" and events[-1] == "retire" and "memory" in events[1:-1]


@pytest.mark.parametrize("failing", ["after_set", "insert_answer"])
async def test_a_set_whose_step_after_its_insert_fails_still_retires_again(
    stored: tuple[MemoryStore, list[str]], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A labelled write over Alice's deleted kept head whose hypothesis status step fails
    once the row is in, or whose insert is sent and lands but its answer is lost: the
    write fails, and the id's links are retired again whatever it failed at. Fails when
    the second retirement is skipped with the step, or waits for an insert answered; or
    when the insert not confirmed in records no `memory_belief_sources_retire` failure,
    whose repair covers a row that lands after the retirement."""
    from server.memory.app import projection_failures as pf

    store, events = stored
    memory_id = await _deleted_kept_head(store)
    retired: list[str] = []

    async def retire(org: str, shadow: str, rows: list[Any], **kw: Any) -> None:
        retired.extend(mid for _, mid in rows)

    recorded: list[dict[str, Any]] = []

    async def record(**kw: Any) -> str:
        recorded.append(kw)
        return "f1"

    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(pf, "record_projection_failure", record)
    monkeypatch.setattr(labels, "naive_utc_now", lambda: NOW)
    if failing == "after_set":
        monkeypatch.setattr(memory_write.kind_status, "after_set", _unavailable)
    else:
        insert = store.insert

        def lost(table: str, rows: list[dict[str, Any]]) -> None:
            insert(table, rows)
            if table == "loom.memory":
                raise RuntimeError("the backend is unavailable once the insert was sent")

        monkeypatch.setattr(store, "insert", lost)
    with pytest.raises(RuntimeError, match="unavailable"):
        await memory_write.handle_memory_set(
            _body(LABELLED, user_id="alice", value="w", per_item_outcome="labelled", classify=False)
        )
    row = _shadow_head(store)
    assert (str(row["memory_id"]), row["tombstoned_at"]) == (memory_id, None)
    assert row["label_set_id"] == LABELLED.label_set_id
    assert retired == [memory_id] * 2
    if failing == "after_set":
        assert recorded == []
    else:
        (failure,) = recorded
        assert (failure["projection"], failure["error"], failure["payload"]) == (
            pf.LINKS_RETIRE,
            labels.UNCONFIRMED,
            {"memory_ids": [memory_id], "through": NOW.isoformat()},
        )


async def _unavailable(*a: Any, **kw: Any) -> None:
    raise RuntimeError("the backend is unavailable")


async def test_a_set_whose_second_retirement_fails_answers_and_records_it(
    stored: tuple[MemoryStore, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retirement once the row is in fails: memory.set answers the row it stored and a
    `memory_belief_sources_retire` failure names it under the shadow, for the repair to
    retire its links. Fails when the write answers an error for a stored row, or nothing
    is recorded."""
    from server.memory.app import projection_failures as pf

    store, events = stored
    memory_id = await _deleted_kept_head(store)
    calls: list[str] = []

    async def second_fails(*a: Any, **kw: Any) -> None:
        calls.append("retire")
        if len(calls) == 2:
            raise RuntimeError("the backend is unavailable")

    recorded: list[dict[str, Any]] = []

    async def record(**kw: Any) -> str:
        recorded.append(kw)
        return "f1"

    monkeypatch.setattr(apart_turns, "retire_links_of", second_fails)
    monkeypatch.setattr(pf, "record_projection_failure", record)
    monkeypatch.setattr(labels, "naive_utc_now", lambda: NOW)
    out = await memory_write.handle_memory_set(
        _body(LABELLED, user_id="alice", value="w", per_item_outcome="labelled", classify=False)
    )
    assert out.memory_id == memory_id and calls == ["retire", "retire"]
    (failure,) = recorded
    assert {
        k: failure[k]
        for k in ("org", "namespace", "agent", "projection", "memory_keys", "payload", "user_id")
    } == {
        "org": "acme",
        "namespace": "c~derived",
        "agent": "a",
        "projection": pf.LINKS_RETIRE,
        "memory_keys": ["k"],
        "payload": {"memory_ids": [memory_id], "through": NOW.isoformat()},
        "user_id": "alice",
    }


async def test_a_set_refused_before_its_row_stores_no_label_state(
    stored: tuple[MemoryStore, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin of the version the write is served and the blacklist each refuse the write
    after its head is read, and nothing of it is stored, its label state included."""
    store, events = stored

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=("c",), shadows={"c~derived": (LABELLED.label_set_id,)}
        )

    monkeypatch.setattr(label_scope, "scope", scope)
    await memory_write.handle_memory_set(_body(LABELLED, classify=False))
    _shadow_head(store)["pinned"] = 1
    events.clear()
    with pytest.raises(HTTPException) as pinned:
        await memory_write.handle_memory_set(_body(LABELLED, value="w", classify=False))
    assert pinned.value.detail["code"] == "PINNED_CONFLICT"
    with pytest.raises(HTTPException) as blacklisted:
        await memory_write.handle_memory_set(
            _body(LABELLED, memory_key="k2", value="a secret", classify=False)
        )
    assert blacklisted.value.detail["code"] == "BLACKLISTED"
    assert events == []
    assert _shadow_head(store)["value"] == '"v"'


async def test_a_set_over_a_hidden_version_is_counted_as_a_new_head(
    stored: tuple[MemoryStore, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the org's limit a write over a key whose only live version its caller is not
    served is refused as one over a key with none: a hidden version is never counted."""
    from server.core import org_quota
    from server.core.errors import QuotaExceededError
    from server.settings import settings

    store, _ = stored
    await memory_write.handle_memory_set(_body(OTHER, classify=False))

    async def counted(org: str, unit: str) -> int:
        return 1

    org_quota.reset()
    monkeypatch.setattr(settings, "org_default_max_memories", 1)
    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(org_quota, "counted_usage", counted)
    org_quota.hold("acme", org_quota.MEMORIES)
    try:
        with pytest.raises(QuotaExceededError):
            await memory_write.handle_memory_set(_body(LABELLED, value="w", classify=False))
        assert _shadow_head(store)["label_set_id"] == OTHER.label_set_id
    finally:
        org_quota.reset()

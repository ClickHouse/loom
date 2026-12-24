"""Where a labelled write's rows land and what they carry: a label that names a namespace
stores the memory version row, its search document and its chunks, and a document with its
chunks, under the target's derived shadow with every label column; a write with only
removals stays in the target with them; a document stored apart is judged by its target. A
head of another label set lends the write nothing but keeps its lock, pin, hold and writer
and stays one live head, and the target's head keeps its lock, writer and precondition
under a key a labelled write stores apart. A labelled write retires the rows of
its own set alone and flags none, and its label state is stored only right before its row."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope
from server.core.errors import ValidationError
from server.core.hashing import served_content_sha256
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
from server.memory.domain.conflicts import ConflictPeer, ConflictResult, pinned_key_text
from server.memory.domain.labels import LabelSet
from server.memory.store import search_document_row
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


# --- a key or address another label set holds in the shadow -----------------------------

OTHER = LabelSet(("r9#0",), (), "bot", "agent")


def _head(label: LabelSet) -> Any:
    return SimpleNamespace(label_set_id=label.label_set_id, value="theirs", sensitivity="")


def _body(label: LabelSet | None, **kw: Any) -> MemorySetInput:
    body = MemorySetInput(
        **{"org": "acme", "namespace": "c", "agent": "a", "memory_key": "k", "value": "v", **kw}
    )
    body._label = label
    return body


def test_a_memory_set_continues_only_a_head_of_its_own_label_set() -> None:
    own, other = _head(LABELLED), _head(OTHER)
    assert memory_write._own_head(_body(LABELLED), own) is own
    assert memory_write._own_head(_body(LABELLED), other) is None
    # A target holds unlabelled heads, which every write into it continues.
    target = SimpleNamespace(label_set_id=0)
    assert memory_write._own_head(_body(REMOVALS_ONLY), target) is target
    assert memory_write._own_head(_body(None), other) is other


def test_a_head_of_another_set_lends_the_new_row_nothing() -> None:
    body = _body(LABELLED)
    w = _SetWrite(
        input=body,
        version=7,
        retyped_from="",
        existing=memory_write._own_head(body, _head(OTHER)),
        expires_at=None,
        serialized_value='"v"',
    )
    memory_write._set_build_memory_row(w)
    assert not w.had_existing_row and w.memory_row["label_set_id"] == LABELLED.label_set_id


def _key_row(namespace: str, value: str, *, label: LabelSet | None = None, version: int = 1) -> Any:
    """A live head of key `k` in `namespace`, of `label`'s set (None: unlabelled)."""
    import server.memory.store as memory_repo

    return memory_repo.MemoryRow(
        memory_id=f"m-{namespace}-{version}",
        org="acme",
        namespace=namespace,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value=value,
        confidence=1.0,
        created_at=NOW,
        version=version,
        expires_at=None,
        pinned=False,
        status="active",
        label_set_id=label.label_set_id if label is not None else 0,
    )


def _reading(monkeypatch: pytest.MonkeyPatch, shadow_head: Any) -> list[tuple[str, Any]]:
    """A conditional write's strong re-read on ClickHouse, with `shadow_head` the key's head
    in `c~derived` and the target's head `ours`. Returns the namespaces it reads."""
    import server.memory.store as memory_repo

    reads: list[tuple[str, Any]] = []

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        reads.append((identity.namespace, kw))
        return _key_row("c", "ours") if identity.namespace == "c" else shadow_head

    monkeypatch.setattr(memory_write.pg, "enabled", lambda: False)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", get_by_key)
    monkeypatch.setattr(memory_write, "request_scope", lambda: None)
    return reads


@pytest.mark.parametrize(("label", "stored"), [(LABELLED, "c~derived"), (None, "c")])
async def test_a_conditional_write_checks_the_head_where_its_row_lands(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None, stored: str
) -> None:
    reads = _reading(monkeypatch, _key_row("c~derived", "theirs", label=OTHER))
    body = _body(label, if_match_sha256=served_content_sha256("ours"))
    w = SimpleNamespace(input=body, existing=None, head=None, target_head=None)
    if label is None:  # an unlabelled write continues whatever the target holds
        await memory_write._set_check_if_match(w)  # type: ignore[arg-type]
        assert w.existing is not None
    else:  # another set's head, which this caller may not read, meets no hash
        with pytest.raises(HTTPException) as refused:
            await memory_write._set_check_if_match(w)  # type: ignore[arg-type]
        assert refused.value.status_code == 409
        assert refused.value.detail["current_sha256"] == "" and w.existing is None
    # A read for a write reads the rows of the namespace it names, and no other.
    ((namespace, kw),) = reads
    assert namespace == stored and kw["strong"] is True


@pytest.mark.parametrize("pg", [False, True])
async def test_a_labelled_write_continuing_no_head_compares_the_targets_hash(
    monkeypatch: pytest.MonkeyPatch, pg: bool
) -> None:
    """A reader of both names read the target's head where the shadow holds none: its hash
    holds for the labelled write as it does unlabelled, and the head lends the new row
    nothing. Another hash is refused with the head's own."""
    target = _key_row("c", "ours")
    _reading(monkeypatch, None)
    monkeypatch.setattr(memory_write.pg, "enabled", lambda: pg)
    for sent in (served_content_sha256("ours"), served_content_sha256("older")):
        w = SimpleNamespace(
            input=_body(LABELLED, if_match_sha256=sent),
            existing=None,
            head=None,
            target_head=target,
        )
        if sent == memory_write.served_sha256(target):
            await memory_write._set_check_if_match(w)  # type: ignore[arg-type]
        else:
            with pytest.raises(HTTPException) as refused:
                await memory_write._set_check_if_match(w)  # type: ignore[arg-type]
            assert refused.value.detail["current_sha256"] == memory_write.served_sha256(target)
        assert w.existing is None


@pytest.mark.parametrize("readable", [True, False])
async def test_a_create_only_write_over_another_sets_head_is_refused(
    monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    """A labelled write is served in place of a live head another set wrote at its key in
    the shadow: `absent` fails over it, with its hash for a caller who reads it, and with
    none for one who does not."""
    theirs = _key_row("c~derived", "theirs", label=OTHER)

    async def hides(org: str, namespace: str, row: object) -> bool:
        return row is not None and not readable

    monkeypatch.setattr(label_scope, "hides", hides)
    w = SimpleNamespace(
        input=_body(LABELLED, if_match_sha256="absent"),
        existing=None,
        head=theirs,
        target_head=None,
    )
    with pytest.raises(HTTPException) as refused:
        await memory_write._set_check_if_match(w)  # type: ignore[arg-type]
    assert refused.value.status_code == 409
    sha = memory_write.served_sha256(theirs) if readable else ""
    assert refused.value.detail["current_sha256"] == sha
    # A deleted head of another set holds no key.
    deleted = theirs.model_copy(update={"tombstoned_at": NOW})
    w.head = deleted
    await memory_write._set_check_if_match(w)  # type: ignore[arg-type]


def test_a_hash_is_compared_with_the_head_a_keyed_read_serves_first() -> None:
    older, newer = _key_row("c", "a"), _key_row("c~derived", "b", label=OTHER, version=2)
    assert memory_write._served_first([older, newer]) is newer
    retired = newer.model_copy(update={"status": "superseded"})
    assert memory_write._served_first([older, retired]) is older
    assert memory_write._served_first([]) is None


def test_a_document_continues_only_a_head_of_its_own_label_set() -> None:
    body = KnowledgeUpsertInput(org="acme", namespace="c~derived", source_uri="a.md", content="t")
    body._label_columns = labels.label_columns(LABELLED)
    own = SimpleNamespace(label_set_id=LABELLED.label_set_id)
    other = SimpleNamespace(label_set_id=OTHER.label_set_id)
    assert knowledge_writes._continued(body, own) is own
    assert knowledge_writes._continued(body, other) is None
    # A write the wire handler computed no label for (an in-process writer) continues it.
    plain = body.model_copy()
    plain._label_columns = {}
    assert knowledge_writes._continued(plain, other) is other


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
        label_set_id=_label_set_id(_body(label)),
    )
    assert len(rows) == peers


async def test_an_upsert_stores_its_label_state_only_once_judged_and_prepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal leaves no label state: `replaces` is refused before anything is written,
    and the label set and removals are stored by the prepared write, before its rows."""
    recorded: list[str] = []

    async def label_for_write(ctx: Any, declared: Any) -> LabelSet:
        return LABELLED

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        recorded.append(target)

    async def upsert(body: KnowledgeUpsertInput, **kw: Any) -> Any:
        assert recorded == []  # nothing stored before the write is judged
        await kw["before_store"]()
        raise RuntimeError("stop after the label state")

    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(knowledge_writes, "handle_knowledge_upsert", upsert)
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
    refused 403 `review_required`. An unlabelled write is held as a proposal, and a
    labelled write the rule does not cover is stored."""
    from server.core.errors import AuthInsufficientError
    from server.memory.domain import review_policy
    from server.memory.store import review_gate

    rules = {"c": review_policy.INDEPENDENT}

    async def read(_ch: Any, org: str, namespaces: Any) -> dict[str, Any]:
        return {n: review_policy.NamespaceRules(rules.get(n, "")) for n in namespaces}

    monkeypatch.setattr(review_gate, "_writer", lambda: "sa:bot")
    monkeypatch.setattr(review_gate, "read", read)

    def w(label: LabelSet | None, **kw: Any) -> Any:
        return SimpleNamespace(input=_body(label, **kw), existing=None, restated=False)

    for refused in (w(LABELLED), w(LABELLED, proposed=True)):
        with pytest.raises(AuthInsufficientError) as e:
            await memory_write._review_outcome(refused, None)
        assert e.value.extra["reason"] == "review_required"
        assert e.value.message == review_policy.HELD_APART
    held = w(REMOVALS_ONLY)
    assert await memory_write._review_outcome(held, None) is True
    assert held.input.proposed is True
    rules.clear()
    assert await memory_write._review_outcome(w(LABELLED), None) is False


# --- what a head of another label set still holds ----------------------------------------


def _other_head(**kw: Any) -> Any:
    """A live head of `OTHER` under the key, with its own lock, pin, id and holder."""
    row = {
        "label_set_id": OTHER.label_set_id,
        "memory_id": "m-theirs",
        "pinned": False,
        "lock_mode": "",
        "lock_until": None,
        "lock_reason": "kept for the audit",
        "locked_by": "ana@example.com",
        "tombstoned_at": None,
    }
    return SimpleNamespace(**{**row, **kw})


@pytest.mark.parametrize("mode", ["read_only", "no_delete"])
def test_a_locked_head_of_another_set_refuses_the_write_naming_only_the_key(mode: str) -> None:
    """The write would replace the row for its readers, as a deletion would: either lock
    mode refuses it, and the refusal names the key the caller sent and nothing of the row."""
    with pytest.raises(HTTPException) as refused:
        memory_write._guard_other_head(_other_head(lock_mode=mode), _body(LABELLED), "")
    assert refused.value.status_code == 423
    detail = json.dumps(refused.value.detail)
    assert refused.value.detail["memory_key"] == "k"
    assert not any(t in detail for t in ("m-theirs", "the audit", "ana@example.com", mode))
    # The caller's keyed memory.unlock reads only its own sets: the answer names no unlock.
    assert "unlock" not in detail


def test_a_pinned_head_of_another_set_is_replaced_only_by_a_pin() -> None:
    pinned = _other_head(pinned=True)
    with pytest.raises(HTTPException) as refused:
        memory_write._guard_other_head(pinned, _body(LABELLED), "")
    assert refused.value.status_code == 409
    detail = refused.value.detail
    assert (detail["code"], detail["pinned_blocker_id"], detail["peer_ids"]) == (
        "PINNED_CONFLICT",
        "",
        [],
    )
    # It names the key alone, and no way round the pin.
    assert detail["message"] == pinned_key_text("k")
    assert memory_write._guard_other_head(pinned, _body(LABELLED, pinned=True), "") is None
    dry = memory_write._guard_other_head(pinned, _body(LABELLED, dry_run=True), "")
    assert dry is not None and (dry.conflict_verdict, dry.memory_id) == ("rejected", "")
    assert "memory.update" not in dry.next
    # A deleted head, or one with nothing to protect, is replaced.
    assert (
        memory_write._guard_other_head(
            _other_head(pinned=True, tombstoned_at=NOW), _body(LABELLED), ""
        )
        is None
    )
    assert memory_write._guard_other_head(_other_head(), _body(LABELLED), "") is None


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


def test_a_code_member_replaces_only_a_head_of_another_set_they_wrote() -> None:
    """A member revises only their own rows, whichever label set wrote the head: one another
    principal wrote is refused 403, naming the key the caller sent and nothing of the row."""
    from server.memory.app.provenance import writer_actor

    with _as_code_member("bob"):
        mine = writer_actor()
        assert memory_write._guard_other_head(_other_head(actor=mine), _body(LABELLED), "") is None
        with pytest.raises(HTTPException) as refused:
            memory_write._guard_other_head(_other_head(actor="human:ana"), _body(LABELLED), "")
    assert refused.value.status_code == 403
    assert refused.value.detail["memory_key"] == "k"
    detail = json.dumps(refused.value.detail)
    assert not any(t in detail for t in ("ana", "m-theirs", "c~derived"))
    # Outside the member rule the writer of the head decides nothing.
    assert (
        memory_write._guard_other_head(_other_head(actor="human:ana"), _body(LABELLED), "") is None
    )


# --- the target's head under a key a labelled write stores apart --------------------------


def _over_target(monkeypatch: pytest.MonkeyPatch, row: Any) -> list[str]:
    """A memory.set pass up to its guards, with `row` the key's head in `c` and none in its
    shadow. Returns the namespaces its head reads name, as they are made."""
    import server.memory.store as memory_repo
    from server.memory.app import conflicts

    read: list[str] = []

    async def get_by_key(identity: Any, **kw: Any) -> Any:
        read.append(identity.namespace)
        return row if identity.namespace == "c" else None

    async def resolved(input: MemorySetInput) -> Any:
        return input, input.memory_type, ""

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key_for_write", get_by_key)
    monkeypatch.setattr(memory_write, "_set_resolve_type", resolved)
    monkeypatch.setattr(memory_write, "_key_holder", nothing)
    monkeypatch.setattr(memory_write.org_quota, "refuse", nothing)
    monkeypatch.setattr(memory_write, "request_scope", lambda: None)
    monkeypatch.setattr(memory_write, "get_client", lambda: None)
    monkeypatch.setattr(memory_write.pg, "enabled", lambda: False)
    monkeypatch.setattr(conflicts, "start_write_config", lambda *a: None)
    return read


@pytest.mark.parametrize(("label", "read"), [(LABELLED, ["c~derived", "c"]), (None, ["c"])])
async def test_only_a_write_stored_apart_reads_the_targets_head_too(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None, read: list[str]
) -> None:
    target = _other_head(label_set_id=0)
    reads = _over_target(monkeypatch, target)
    got = await memory_write._set_fetch_existing(_body(label), None)
    assert reads == read
    # An unlabelled write continues the target's head itself, and reads no second one.
    assert (got.head, got.target_head) == ((None, target) if label else (target, None))


@pytest.mark.parametrize("mode", ["read_only", "no_delete"])
async def test_a_labelled_write_over_a_locked_key_of_its_target_is_refused(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A row stored apart is served in place of the target's head at its key to a reader of
    both names, who loses that row as by a deletion: either lock mode on it refuses the
    write before anything is embedded, naming the key alone."""
    _over_target(monkeypatch, _other_head(label_set_id=0, lock_mode=mode))
    with pytest.raises(HTTPException) as refused:
        await memory_write._memory_set_once(_body(LABELLED))
    assert refused.value.status_code == 423 and refused.value.detail["memory_key"] == "k"
    assert not any(t in json.dumps(refused.value.detail) for t in ("m-theirs", "the audit"))


async def test_a_labelled_write_over_a_code_members_key_of_its_target_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A code-namespace member stores apart only over a head of the target they wrote."""
    _over_target(monkeypatch, _other_head(label_set_id=0, actor="human:ana"))
    with _as_code_member("bob"), pytest.raises(HTTPException) as refused:
        await memory_write._memory_set_once(_body(LABELLED))
    assert refused.value.status_code == 403 and refused.value.detail["memory_key"] == "k"
    assert "ana" not in json.dumps(refused.value.detail)


@pytest.mark.parametrize("label", [LABELLED, None])
async def test_a_create_only_write_over_a_live_key_of_its_target_is_refused(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None
) -> None:
    """A reader of both names is served a row stored apart in place of the target's live
    head: `absent` fails over that head for a labelled write as it does unlabelled, with
    the head's hash."""
    import server.memory.store as memory_repo

    target = memory_repo.MemoryRow(
        memory_id="m-target",
        org="acme",
        namespace="c",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="ours",
        confidence=1.0,
        created_at=NOW,
        version=1,
        expires_at=None,
        pinned=False,
        status="active",
    )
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
async def test_a_held_document_of_another_set_keeps_its_source_tags(
    monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """The hold check reads the document at the address, whichever set wrote it; for one of
    another set it is worded as for a caller who reads no hold."""
    from server.knowledge.app import legal_holds

    checked: list[tuple[Any, Any]] = []

    async def kept(org: str, namespace: str, writes: Any, **kw: Any) -> None:
        checked.append((writes["a.md"][0], kw["caller_is_admin"]))

    monkeypatch.setattr(legal_holds, "assert_tags_kept", kept)
    body = KnowledgeUpsertInput(org="acme", namespace="c~derived", source_uri="a.md", content="t")
    stored = SimpleNamespace(label_set_id=OTHER.label_set_id, tags=["source:crm"])
    await knowledge_writes._holds_kept(body, stored, stored if own else None)
    assert checked == [(stored, None if own else False)]


async def test_an_upsert_over_another_sets_document_counts_only_its_own_chunks() -> None:
    """The reply's `chunks_superseded` counts the live chunks of the write's own label set:
    those of a document another set wrote at the shadow's address are no answer of it."""
    labelled = KnowledgeUpsertInput(
        org="acme", namespace="c~derived", source_uri="a.md", content="t"
    )
    labelled._label_columns = labels.label_columns(LABELLED)
    plain = KnowledgeUpsertInput(org="acme", namespace="c", source_uri="a.md", content="t")
    assert knowledge_writes._own_set(labelled) == LABELLED.label_set_id
    assert knowledge_writes._own_set(plain) is None
    live = [OTHER.label_set_id] * 3  # the chunks another set's document holds there

    class Rows:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, int]:
            of_set = params.get("lsid")
            assert ("label_set_id = {lsid:UInt64}" in sql) is (of_set is not None)
            return {"n": sum(1 for s in live if of_set in (None, s))}

    async def count(body: KnowledgeUpsertInput) -> int:
        return await chunks_repo.count_active_for_doc(
            "acme", body.namespace, "a.md", label_set_id=knowledge_writes._own_set(body), ch=Rows()
        )

    assert await count(labelled) == 0
    assert await count(plain) == 3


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


async def _land_labelled(monkeypatch: pytest.MonkeyPatch, judged: ConflictResult) -> Any:
    """A labelled memory.set the conflict check judges `judged`, through its verdict and its
    write, ClickHouse-only: the verdict it answers before the write (`verdict`, `peers`) and
    once its row landed (`landed`), the flags it asked for (`marked`: namespace, peer ids),
    where it asked whether the row is owed the resolver (`owed_in`), and the write (`w`)."""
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
    run.w = _SetWrite(
        input=_body(LABELLED),
        version=7,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value='"v"',
    )
    memory_write._set_build_memory_row(run.w)
    run.w.embedder = SimpleNamespace(model_name="m")
    run.w.excerpt, run.w.embedding = "v", [0.0, 1.0]
    run.w.key_embedding, run.w.key_text = [0.0, 0.0], ""
    cfg, run.verdict, run.peers, dry = await set_commit._set_conflict_verdict(run.w, config())
    assert dry is None
    run.landed = await set_commit._set_dual_write(run.w, None, cfg, run.verdict)
    return run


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
        )
        memory_write._set_build_memory_row(w)
        assert await memory_write._verdict_generations(w) == {**captured, **policy}


# --- the key lock and the label state of a memory write -----------------------------------


@pytest.mark.parametrize(("label", "locked"), [(LABELLED, "c~derived"), (None, "c")])
@pytest.mark.parametrize("conditional", [False, True])
async def test_a_pin_or_conditional_write_locks_the_key_where_its_row_lands(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet | None, locked: str, conditional: bool
) -> None:
    """An unpin or a retirement of a shadow row locks the key in the shadow: a pin of the
    same row takes that lock, so the two exclude each other."""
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
    # A conditional write stored apart holds the target's key too, which an unlabelled
    # conditional write of it holds, the names in sorted order.
    assert taken == (["c", locked] if conditional and label else [locked])


async def test_a_memory_set_stores_its_label_state_only_right_before_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write refused before its row leaves no label set or removal entry; the state is
    stored by the write about to store its row, and never by a dry run."""
    recorded: list[str] = []

    async def label_for_write(ctx: Any, declared: Any) -> LabelSet:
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
    await memory_write._store_label_state(_body(LABELLED, dry_run=True))
    await memory_write._store_label_state(_body(None))
    assert recorded == []
    await memory_write._store_label_state(_body(LABELLED))
    assert recorded == ["c"]


# --- memory.set's passes over the in-process store ---------------------------------------


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryStore, list[str]]:
    """memory.set over the in-process `loom.memory`, ClickHouse-only, and what it stores in
    order: `label state` for each `labels.record_write`, then each table it inserts into.
    The blacklist holds one pattern, `secret`, for `c`."""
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

    monkeypatch.setattr(store, "insert", inserted)
    monkeypatch.setattr(labels, "record_write", record_write)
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


async def test_a_set_refused_before_its_row_stores_no_label_state(
    stored: tuple[MemoryStore, list[str]],
) -> None:
    """A pin of another set's head and the blacklist each refuse the write after its head
    is read, and nothing of it is stored, its label state included."""
    store, events = stored
    await memory_write.handle_memory_set(_body(OTHER, classify=False))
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
    assert _shadow_head(store)["label_set_id"] == OTHER.label_set_id


async def test_a_code_member_naming_another_set_replaces_no_head_they_did_not_write(
    stored: tuple[MemoryStore, list[str]],
) -> None:
    """A member picks a write's label set through what it cites: a set other than the
    head's still replaces only the member's own row."""
    store, events = stored
    with _as_code_member("ana"):
        await memory_write.handle_memory_set(_body(OTHER, classify=False))
    events.clear()
    with _as_code_member("bob"), pytest.raises(HTTPException) as refused:
        await memory_write.handle_memory_set(_body(LABELLED, value="bob's", classify=False))
    assert refused.value.status_code == 403 and events == []
    assert _shadow_head(store)["label_set_id"] == OTHER.label_set_id
    with _as_code_member("ana"):
        await memory_write.handle_memory_set(_body(LABELLED, value="ana's", classify=False))
    assert _shadow_head(store)["label_set_id"] == LABELLED.label_set_id


async def test_a_set_over_another_sets_live_head_adds_no_head_to_the_org_count(
    stored: tuple[MemoryStore, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the org's limit, as under the Postgres authority, a write that replaces another
    set's live head is admitted, and one that adds a head at a new key is refused."""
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
        await memory_write.handle_memory_set(_body(LABELLED, value="w", classify=False))
        assert _shadow_head(store)["label_set_id"] == LABELLED.label_set_id
        with pytest.raises(QuotaExceededError):
            await memory_write.handle_memory_set(_body(LABELLED, memory_key="k2", classify=False))
    finally:
        org_quota.reset()

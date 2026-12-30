"""A proposal's citations on the write path, and the guards that keep the grade `cited`
to rows whose references the server checked."""

from __future__ import annotations

import json
from typing import Any

import pydantic
import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.app import citations
from server.knowledge.domain import citation_pointer
from server.memory.api.models_bulk import _BulkSetEntry
from server.memory.api.models_crud import MAX_PROPOSAL_CITATIONS, MemorySetInput
from server.memory.api.models_proposals import ProposalCitationCheck
from server.memory.app import proposal_citations, write
from server.memory.app.copy_ops import copied_memory_row
from server.memory.domain.grounding import CITED, VERBATIM
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from server.transport.mcp_schemas import _strip_blob_fields_from_knowledge
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_rmt_write_is_typed import _every_column_row

SHA = "a" * 64
QUOTE = "keeps every pinned row. It drops"


def _token(n: int = 0) -> str:
    return f"{n}:32:{'b' * 64}"


def _reference(key: str = "handbook", tokens: int = 1, **changed: Any) -> dict[str, Any]:
    return {
        "kind": "document",
        "namespace": "kb",
        "key": key,
        "version": 1,
        "sha256": SHA,
        "doc_sha256": "",
        "recheck": [_token(n) for n in range(tokens)],
        "missed": 0,
        **changed,
    }


def _write(**more: Any) -> MemorySetInput:
    cited = [{"ref": {"key": "handbook", "version": 1}, "quote": QUOTE}]
    fields = {"org": "o", "namespace": "kb", "agent": "a", "memory_key": "k", "value": "v"}
    return MemorySetInput.model_validate({**fields, "citations": cited, **more})


async def test_citations_need_proposed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a direct write with citations is stored, graded, or issues a
    statement before it is refused."""
    ch = RecordingCH().install(monkeypatch)
    sent = _write()
    with pytest.raises(ValidationError) as refused:
        await write._handle_memory_set(sent)
    assert refused.value.status_code == 422
    assert refused.value.to_detail()["code"] == "VALIDATION_FAILED"
    assert refused.value.extra == {"reason": "citations_need_proposed"}
    assert (sent._grounding, sent._evidence) == ("", "")
    assert ch.calls == []


def test_the_wire_model_bounds_the_citations() -> None:
    cited = {"ref": {"key": "handbook", "version": 1}, "quote": QUOTE}
    assert len(_write(citations=[cited] * MAX_PROPOSAL_CITATIONS).citations) == 10
    with pytest.raises(pydantic.ValidationError):
        _write(citations=[cited] * (MAX_PROPOSAL_CITATIONS + 1))
    # No body sets the grade or the stored references.
    claimed = _write(_grounding=CITED, _evidence="{}", grounding=CITED, evidence="{}")
    assert (claimed._grounding, claimed._evidence) == ("", "")


def test_a_bulk_entry_cannot_claim_the_cited_grade() -> None:
    """Fails when a bulk entry, which sets the column directly and carries no checked
    reference, stores the grade `cited`."""
    with pytest.raises(pydantic.ValidationError) as refused:
        _BulkSetEntry(memory_key="k", value="v", grounding=CITED, evidence='{"citations": []}')
    assert "cited" in str(refused.value)
    # The grades of the extraction pass stay an entry's to set.
    kept = _BulkSetEntry(memory_key="k", value="v", grounding=VERBATIM, evidence="we said so")
    assert (kept.grounding, kept.evidence) == (VERBATIM, "we said so")


def _copy(src: Any, namespace: str) -> dict[str, Any]:
    return copied_memory_row(
        src,
        org=src.org,
        namespace=namespace,
        agent="b",
        memory_key="k2",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=7,
        value='"v"',
        from_memory_id=src.memory_id,
        from_namespace=src.namespace,
        actor="human:carol",
    )


def test_a_copy_into_another_namespace_drops_the_references() -> None:
    """Fails when a copy written into another namespace names a document of the
    source's namespace, or keeps the grade without the references."""
    stored = citation_pointer.wrap([_reference(namespace="src-ns")])
    cited = {"grounding": CITED, "evidence": stored, "user_id": "-", "session_id": "-"}
    src = _every_column_row().model_copy(update=cited)
    away = _copy(src, "dst-ns")
    assert (away["grounding"], away["evidence"]) == ("", "")
    # A copy of a namespace-wide row inside its namespace is read by the same readers
    # and keeps both.
    home = _copy(src, src.namespace)
    assert (home["grounding"], home["evidence"]) == (CITED, stored)
    # A copy is namespace-wide: one of a user's or a session's row would show every
    # reader of the namespace what that scope's proposal was allowed to cite.
    for scope in ({"user_id": "alice"}, {"session_id": "s1"}):
        own = _copy(src.model_copy(update=scope), src.namespace)
        assert (own["user_id"], own["session_id"]) == ("-", "-")
        assert (own["grounding"], own["evidence"]) == ("", ""), scope
    # Another grade's evidence travels as it did.
    quoted = _every_column_row().model_copy(update={"grounding": VERBATIM, "evidence": "said"})
    carried = _copy(quoted, "dst-ns")
    assert (carried["grounding"], carried["evidence"]) == (VERBATIM, "said")


def test_the_references_survive_the_write_retry_copy() -> None:
    """Fails when the copy a retried write starts from loses the grade or the
    references the first pass checked: the retry would store a proposal without them."""
    sent = _write(proposed=True)
    sent._grounding, sent._evidence = CITED, citation_pointer.wrap([_reference()])
    for again in (sent.model_copy(), sent.model_copy(update={"memory_type": "semantic"})):
        assert (again._grounding, again._evidence) == (sent._grounding, sent._evidence)
    assert "_evidence" not in sent.model_dump() and "_grounding" not in sent.model_dump()


def test_the_pin_tool_hides_citations() -> None:
    """Fails when the pin tool, which takes no proposal, lists `citations`, or the
    write tool stops listing it."""
    schema = MemorySetInput.model_json_schema()
    assert "citations" in schema["properties"]
    pin = _strip_blob_fields_from_knowledge("memory.pin", schema)
    assert "citations" not in pin["properties"] and "pinned" not in pin["properties"]
    listed = _strip_blob_fields_from_knowledge("memory.set", schema)
    assert "citations" in listed["properties"]


KEPT = 7  # the label set of alice's kept version of a document, under the shadow of `kb`
LABELLED = 8  # the label set of a labelled document of alice's, under the shadow of `kb`


REMOVAL = "finance#0:default_label"  # a removal entry the writer of `_reads` may not hold


def _head(
    namespace: str, user: str, *, version: int = 1, label: int = 0, removed: bool = False
) -> dict[str, Any]:
    """A live head as `documents.share_heads` reads it; `KEPT` gives it alice's kept entry,
    as the version alice keeps of a shared document carries, and `removed` the removal
    entry `REMOVAL`."""
    entries = {KEPT: ["user:alice#kept"], LABELLED: ["user:alice"]}.get(label, [])
    return {
        "source_uri": "handbook",
        "version": version,
        "superseded_at": None,
        "namespace": namespace,
        "user_id": user,
        "label_set_id": label,
        "input_namespaces": entries,
        "reach_removed": [REMOVAL] if removed else [],
    }


def _shared_world(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[tuple[str, str], Any], list[str]]:
    """The heads `share_heads` answers, by (name, address), and the names it read, under a
    check that counts every citation missed. The writer reads no shadow set until a test
    gives it one (`_reads_kept`)."""
    heads: dict[tuple[str, str], Any] = {}
    asked: list[str] = []

    async def share_heads(org: str, namespace: str, keys: list[str], **_k: Any) -> dict[str, Any]:
        assert org == "o"
        asked.append(namespace)
        return {k: heads[(namespace, k)] for k in keys if (namespace, k) in heads}

    async def served(org: str, namespace: str, keys: Any, **_k: Any) -> list[str]:
        return list(keys)

    async def check_citations(org: str, namespace: str, cited: Any) -> Any:
        answers = [CitationAnswer(verdict="unchecked", reason="missing") for _ in cited]
        return type("Out", (), {"citations": answers})()

    monkeypatch.setattr(citations.documents_repo, "share_heads", share_heads)
    monkeypatch.setattr(citations.copy_freshness, "served", served)
    monkeypatch.setattr(citations, "check_citations", check_citations)
    monkeypatch.setattr(citations, "current_auth", lambda: None)
    return heads, asked


def _reads(monkeypatch: pytest.MonkeyPatch, *labels: int, unheld: bool = False) -> None:
    """The writer's scope reads `labels` under the shadow of `kb`, `KEPT` as alice's kept
    set; with none, it reads no shadow set, as the writer of `_shared_world` starts. With
    `unheld`, the writer does not hold the removal entry `REMOVAL` of `kb`."""
    from server.core import label_scope

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        kept = {"kb~derived": frozenset({KEPT})} if KEPT in labels else {}
        shadows = {"kb~derived": labels} if labels else {}
        return label_scope.LabelScope(
            targets=targets,
            shadows=shadows,
            kept=kept,
            unheld={"kb": (REMOVAL,)} if unheld else {},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _refused(write: MemorySetInput) -> int | None:
    """The index a write is refused `citation_not_shared` at; None when it is stored."""
    try:
        await proposal_citations.attach(write)
    except ValidationError as refused:
        assert refused.extra["reason"] == "citation_not_shared"
        return int(refused.extra["index"])
    return None


async def test_a_namespace_wide_write_cites_only_its_own_shared_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a proposal every reader of the namespace reads keeps a reference to
    another namespace's document, to one user's under the namespace, or to one user's
    under its derived shadow that the writer is served, or when a cited address with no
    document, or with one under the shadow the writer is not served, is refused instead of
    counted as missed. Both names are read, whatever the writer may read."""
    heads, asked = _shared_world(monkeypatch)
    here = {"ref": {"key": "handbook", "version": 1}, "quote": QUOTE}
    elsewhere = {"ref": {"key": "runbook", "version": 1, "namespace": "ops"}, "quote": QUOTE}

    for cited, index in (([here, elsewhere], 1), ([elsewhere], 0)):
        with pytest.raises(ValidationError) as refused:
            await proposal_citations.attach(_write(proposed=True, citations=cited))
        assert refused.value.extra == {"reason": "citation_not_shared", "index": index}

    for other in (None, "kb~derived"):
        # One user's document under the namespace, alone or beside a shared one.
        heads.clear()
        heads[("kb", "handbook")] = _head("kb", "alice")
        if other:
            heads[(other, "handbook")] = _head(other, "-")
        asked.clear()
        assert await _refused(_write(proposed=True)) == 0
        assert sorted(asked) == ["kb", "kb~derived"]

    for beside in (False, True):
        # One user's labelled document under the shadow, alone or newer than a shared one
        # under the namespace: hidden from the writer, it answers as no document.
        heads.clear()
        heads[("kb~derived", "handbook")] = _head("kb~derived", "alice", version=2, label=LABELLED)
        if beside:
            heads[("kb", "handbook")] = _head("kb", "-")
        hidden = _write(proposed=True)
        assert await _refused(hidden) is None
        [kept] = citation_pointer.parse(CITED, hidden._evidence, "kb")
        assert (kept["key"], kept["missed"]) == ("handbook", 1)
        # Served it, the writer is refused.
        _reads(monkeypatch, LABELLED)
        assert await _refused(_write(proposed=True)) == 0
        _reads(monkeypatch)

    # No document at the address: stored, and counted as missed.
    heads.clear()
    absent = _write(proposed=True)
    await proposal_citations.attach(absent)
    assert absent._grounding == CITED
    [kept] = citation_pointer.parse(CITED, absent._evidence, "kb")
    assert (kept["key"], kept["recheck"], kept["missed"]) == ("handbook", [], 1)
    assert QUOTE not in absent._evidence

    # A proposal in one user's scope may cite what that user reads elsewhere.
    own = _write(proposed=True, user_id="alice", citations=[elsewhere])
    await proposal_citations.attach(own)
    [kept] = citation_pointer.parse(CITED, own._evidence, "kb")
    assert kept["namespace"] == "ops"


async def test_a_one_user_document_the_writer_does_not_read_answers_as_no_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a one-user document under the namespace that a removal entry hides from
    the writer refuses the proposal: the check answers it missing, and a refusal would
    tell the writer it is there. Stored and counted as missed; a writer who holds the
    entry is refused."""
    heads, _ = _shared_world(monkeypatch)
    heads[("kb", "handbook")] = _head("kb", "alice", removed=True)
    _reads(monkeypatch, unheld=True)
    hidden = _write(proposed=True)
    assert await _refused(hidden) is None
    [kept] = citation_pointer.parse(CITED, hidden._evidence, "kb")
    assert (kept["key"], kept["missed"]) == ("handbook", 1)
    _reads(monkeypatch)
    assert await _refused(_write(proposed=True)) == 0


async def test_a_kept_version_beside_the_shared_document_refuses_only_its_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a person's kept version of a shared document refuses another writer's
    citation of it: that writer is served the shared document under the namespace and
    cites that, and a refusal would tell them the person keeps a version. The person,
    served their kept version, is refused. With no shared document under the namespace,
    the kept version refuses its person alone, and answers as no document to anyone
    else."""
    heads, _ = _shared_world(monkeypatch)
    heads[("kb", "handbook")] = _head("kb", "-")
    heads[("kb~derived", "handbook")] = _head("kb~derived", "alice", version=2, label=KEPT)
    stored = _write(proposed=True)
    assert await _refused(stored) is None
    assert stored._grounding == CITED

    _reads(monkeypatch, KEPT)
    assert await _refused(_write(proposed=True)) == 0

    # The person's older kept version: the person is served the shared document.
    heads[("kb~derived", "handbook")] = _head("kb~derived", "alice", version=0, label=KEPT)
    assert await _refused(_write(proposed=True)) is None
    # Of the same version, the person is served the shared document too.
    heads[("kb~derived", "handbook")] = _head("kb~derived", "alice", version=1, label=KEPT)
    assert await _refused(_write(proposed=True)) is None

    # The kept version alone, with no shared document under the namespace.
    del heads[("kb", "handbook")]
    assert await _refused(_write(proposed=True)) == 0
    _reads(monkeypatch)
    alone = _write(proposed=True)
    assert await _refused(alone) is None
    [kept] = citation_pointer.parse(CITED, alone._evidence, "kb")
    assert (kept["key"], kept["missed"]) == ("handbook", 1)


@pytest.mark.parametrize("named", ["@me", "acl-" + "0" * 24, "crs-" + "0" * 24])
async def test_a_namespace_no_reference_is_kept_for_is_refused(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """Fails when a reference is stored under `@me`, which names another collection
    for each reader, or under a reserved name."""
    monkeypatch.setattr(citations, "current_auth", lambda: None)
    cited = [{"ref": {"key": "handbook", "version": 1, "namespace": named}, "quote": QUOTE}]
    with pytest.raises(ValidationError) as refused:
        await proposal_citations.attach(_write(proposed=True, user_id="alice", citations=cited))
    assert refused.value.extra == {"reason": "citation_namespace", "index": 0}


# ---- the counts a reader is served -------------------------------------------------


class _Check:
    """`recheck_pointers`, recording each call's references."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fails: bool = False) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self.fails = fails
        monkeypatch.setattr(citations, "recheck_pointers", self)

    async def __call__(self, org: str, namespace: str, references: Any) -> list[CitationAnswer]:
        self.calls.append(list(references))
        if self.fails:
            raise RuntimeError("the store did not answer")
        return [
            CitationAnswer(verdict="found", recheck=token, text_sha256=SHA)
            for r in references
            for token in r["recheck"]
        ]


async def _checked(cited: list[list[dict[str, Any]] | None], shape: str = "") -> list[Any]:
    return await proposal_citations.checked("o", "kb", cited, op="memory.proposals", shape=shape)


async def test_rows_that_cite_nothing_make_no_check_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a page without a stored token calls the check, or notes its shape."""
    check = _Check(monkeypatch)
    note_budget_shape("")
    missed_only = [_reference(tokens=0, sha256="", missed=2)]
    out = await _checked([[], missed_only, []], shape="citations")
    assert check.calls == [] and current_budget_shape() == ""
    assert out[0] is None and out[2] is None
    assert out[1] == ProposalCitationCheck(
        checked=True,
        note=citations.NOTE,
        verdict_counts={"found": 0, "not_in_cited_revision": 2, "unchecked": 0},
    )


async def test_one_check_takes_the_rows_whose_tokens_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a page makes a second check call, sends more tokens than one check
    takes, or serves a row past the budget as anything but `checked: false`."""
    check = _Check(monkeypatch)
    note_budget_shape("")
    rows = [[_reference(f"doc-{n}", tokens=20)] for n in range(4)]
    rows.insert(1, [])
    # The last row would fit by itself: every citing row after the first that does not
    # fit is left out, so the page's answer does not depend on a later row's size.
    rows.append([_reference("small", tokens=1)])
    out = await _checked(rows, shape=proposal_citations.CITATIONS_SHAPE)
    [sent] = check.calls
    assert [r["key"] for r in sent] == ["doc-0", "doc-1"]
    # The shape the handler notes is the one the catalog prices.
    assert current_budget_shape() == proposal_citations.CITATIONS_SHAPE
    assert OP_SHAPE_BUDGETS_P99_MS["memory.proposals"] == {proposal_citations.CITATIONS_SHAPE: 700}
    assert [None if c is None else (c.checked, c.reason) for c in out] == [
        (True, ""),
        None,
        (True, ""),
        (False, "over_budget"),
        (False, "over_budget"),
        (False, "over_budget"),
    ]
    assert out[0].verdict_counts == {"found": 20, "not_in_cited_revision": 0, "unchecked": 0}
    assert out[3].verdict_counts == {} and out[3].documents == []


async def test_a_failed_check_reads_unavailable_and_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check that raised fails the caller, or a row's counts read zero
    instead of `unavailable`."""
    check = _Check(monkeypatch, fails=True)
    degradations.begin()
    out = await _checked([[_reference()], [], [_reference("other", tokens=60)]])
    assert len(check.calls) == 1
    assert out[0] == ProposalCitationCheck(checked=False, reason="unavailable")
    assert out[1] is None
    assert out[2] == ProposalCitationCheck(checked=False, reason="over_budget")
    assert any("citations_unread" in note for note in degradations.current())


async def test_a_row_whose_references_were_not_read_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row whose references could not be read answers as one that cites
    nothing, takes a share of the check, or leaves no degradation."""
    check = _Check(monkeypatch)
    degradations.begin()
    out = await _checked([None, [_reference()], [], None])
    assert [len(call) for call in check.calls] == [1]
    assert [None if c is None else (c.checked, c.reason) for c in out] == [
        (False, "unavailable"),
        (True, ""),
        None,
        (False, "unavailable"),
    ]
    assert [note for note in degradations.current() if "citations_unread" in note] == [
        "memory.proposals: citations_unread (2 listed proposals' text was not read)"
    ]

    # Unread rows alone: no check call, and the rows still say why they carry no count.
    check = _Check(monkeypatch)
    assert await _checked([None]) == [ProposalCitationCheck(checked=False, reason="unavailable")]
    assert check.calls == []


def test_a_check_serves_no_stored_hash_or_token() -> None:
    """Fails when the served check gains a field for a stored hash or token."""
    assert set(ProposalCitationCheck.model_fields) == {
        "checked",
        "reason",
        "verdict_counts",
        "reason_counts",
        "note",
        "documents",
    }
    served = json.dumps(ProposalCitationCheck.model_json_schema())
    assert "sha256" not in served and "recheck" not in served

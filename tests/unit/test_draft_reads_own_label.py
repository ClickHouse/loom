"""A document draft that records its author's label (`label_recorded` `computed`) is served
by that label beside the address's newest row: a reader the draft's label leaves out is
served nothing of it, so its text, its existence and every count equal those of the same
world without the draft, in knowledge.get, knowledge.list (its drafts and its
`has_open_draft` and `my_drafts` filters), the counts and listings of waiting drafts, and
knowledge.draft_decide, which answers it as a missing draft. A draft that records no label
of its own (`''`, written by a build that records none, or `carried`) is judged by the
address's row while the address holds what it was written over; once it no longer does,
it is served only to a reader whose scope leaves out no row of its namespace. An erasure of
a label namespace deletes each draft with a version that carries a removal naming it,
whole, but at an address a hold covers.

The address's row here carries no removal, so a read that judges a draft by that row alone
serves the draft's text, its existence and its place under a limit to a reader its own
label leaves out; the clickhouse-local cases run the statements on the real tables.

A defect these fail on: a read, list, count or decision that judges a draft by the address's
newest row alone; a hidden draft that takes a place under a limit; an outdated draft that
records no label served to a reader left out of a row of its namespace; and an erasure of a
label namespace that leaves a reached draft with its text.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, request_work
from server.core.errors import NotFoundError
from server.core.label_scope import LabelScope
from server.erasure.store import steps_labels
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.app import copy_freshness, document_rules, field_masking
from server.knowledge.app import drafts as app
from server.knowledge.domain import drafts as domain
from server.knowledge.store import document_drafts as store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import provenance
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

ORG, NS = "o", "ns"
ENTRY = "r#0:default_label"  # the removal the reader may not hold
AGENT, PERSON = "process:ci-bot", "human:dana"
HIDDEN = "00000000-0000-4000-8000-000000000001"  # the draft its label hides
SHOWN = "00000000-0000-4000-8000-000000000002"  # a draft at another address, served to all

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _install(unheld: bool) -> None:
    """A loader that leaves `ENTRY` out of `NS` for the reader, or holds it."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: (ENTRY,)} if unheld else {})

    label_scope.install(loader)


@pytest.fixture(params=[True, False], ids=["unheld", "held"])
def unheld(request: pytest.FixtureRequest) -> bool:
    """Whether the reader's scope leaves `ENTRY` out."""
    _install(bool(request.param))
    return bool(request.param)


def _head(uri: str, *, revision: int = 2) -> str:
    """The live head of `uri` at `revision`, carrying no removal."""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        f" revision) VALUES ('{ORG}', '{NS}', '{uri}', 'text', [], 7, {revision})"
    )


def _draft(
    draft_id: str,
    uri: str,
    *,
    base: int = 2,
    recorded: str = "computed",
    entries: tuple[str, ...] = (),
    state: str = "open",
    age: int = 0,
) -> str:
    """A draft by AGENT of `uri` on revision `base`, stored `state`, recording the label
    `recorded` with the removals `entries`, written `age` seconds before now."""
    at = f"now64(3) - INTERVAL {age} SECOND"
    return (
        "INSERT INTO loom.document_drafts (org, namespace, source_uri, draft_id, actor, title,"
        " content, content_sha256, base_revision, state, created_at, updated_at, version,"
        f" reach_removed, label_recorded) VALUES ('{ORG}', '{NS}', '{uri}', '{draft_id}',"
        f" '{AGENT}', 'Plan', 'their text', '{'a' * 64}', {base}, '{state}', {at}, {at}, 1,"
        f" {list(entries)}, '{recorded}')"
    )


_WORLD = (ddl("documents"), ddl("document_drafts"), _head("a.md"), _head("b.md"))
# The draft whose recorded label carries ENTRY, at an address whose row carries none,
# newer than the served one beside it, so it would take the first place in a list.
_LABELLED = _draft(HIDDEN, "a.md", entries=(ENTRY,))
_SERVED = _draft(SHOWN, "b.md", age=60)


def _kept(path: Path, *setup: str) -> KeptCH:
    """The database of `setup`, kept under `path`, whose reads answer datetimes."""
    path.mkdir()
    return KeptCH(path, *setup)


def _worlds(path: Path) -> tuple[KeptCH, KeptCH]:
    """The world with the labelled draft, and the same world without it."""
    return _kept(path / "with", *_WORLD, _SERVED, _LABELLED), _kept(
        path / "without", *_WORLD, _SERVED
    )


def _on(monkeypatch: pytest.MonkeyPatch, ch: Any) -> None:
    """Every draft and document read goes to `ch`; no copy source withholds a document,
    the caller writes every namespace and acts as PERSON."""

    async def withheld(*_a: Any, **_k: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def not_hidden(*_a: Any, **_k: Any) -> bool:
        return False

    async def writes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(store, "_default_client", lambda: ch)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: ch)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(copy_freshness, "hidden", not_hidden)
    monkeypatch.setattr(app.authz, "row_reach", writes)
    monkeypatch.setattr(app.authz, "row_in_scope", writes)
    monkeypatch.setattr(document_rules, "review_actor", lambda: PERSON)


async def _scope() -> LabelScope:
    """The reader's scope of the namespace as `knowledge.get` passes it to its drafts read
    (`documents.judged_scope`)."""
    return await documents_repo.judged_scope(ORG, NS)


@pytest.mark.document_drafts
@needs_clickhouse
async def test_the_waiting_counts_and_listings_leave_out_a_draft_its_label_hides(
    unheld: bool, tmp_path: Path
) -> None:
    """The namespace's count of waiting drafts (badges, the worklist, the review queue) and
    their listing, a limit of one included, equal those of the world without the draft
    for a reader its label leaves out, and serve it to one who holds the entry."""
    answers = []
    for ch in _worlds(tmp_path):
        counts = await store.open_counts(ORG, [NS], actor=AGENT, ch=ch)
        listed = await store.open_rows(ORG, [NS], limit=10, ch=ch)
        first = await store.open_rows(ORG, [NS], limit=1, ch=ch)
        answers.append(
            (
                {ns: (c.total, c.mine) for ns, c in counts.items()},
                [r.source_uri for r in listed],
                [r.source_uri for r in first],
            )
        )
    labelled, without = answers
    assert without == ({NS: (1, 1)}, ["b.md"], ["b.md"])
    if unheld:
        assert labelled == without
    else:
        assert labelled == ({NS: (2, 2)}, ["b.md", "a.md"], ["b.md"])


@pytest.mark.document_drafts
@needs_clickhouse
async def test_knowledge_list_serves_no_draft_its_label_hides_nor_selects_its_document(
    unheld: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """knowledge.list's drafts, under a limit of one that the hidden draft, the newest,
    would take, and the documents its `has_open_draft` and `my_drafts` filters keep."""
    monkeypatch.setattr(domain, "DRAFTS_LISTED_MAX", 1)
    answers = []
    for ch in _worlds(tmp_path):
        _on(monkeypatch, ch)
        selection = await app.list_selection(ORG, [NS], has_open_draft=True, my_drafts=False)
        monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
        mine = await app.list_selection(ORG, [NS], has_open_draft=False, my_drafts=True)
        assert selection is not None and mine is not None
        kept = []
        for chosen in (selection, mine):
            params: dict[str, Any] = {}
            term = chosen.term(ORG, params)
            rows = await ch.query_all(
                "SELECT source_uri FROM loom.documents FINAL WHERE org = 'o' AND"
                f" namespace = 'ns' AND {term} ORDER BY source_uri",
                params,
            )
            kept.append([r["source_uri"] for r in rows])
        drafts = await app.listed(ORG, actor=AGENT, mine=[NS], writer_namespaces=[NS])
        answers.append(([(d.source_uri, d.state) for d in drafts], kept))
    labelled, without = answers
    assert without == ([("b.md", "open")], [["b.md"], ["b.md"]])
    if unheld:
        assert labelled == without
    else:
        assert labelled == ([("a.md", "open")], [["a.md", "b.md"], ["a.md", "b.md"]])


@pytest.mark.document_drafts
@needs_clickhouse
async def test_a_draft_at_an_address_whose_row_is_hidden_takes_no_place_under_the_list_limit(
    unheld: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A draft that records a label the reader holds, at an address whose newest row
    carries ENTRY, is left out of the listing's read itself, as the address answers as
    missing: under a limit of one it would otherwise take the place of the draft served."""
    monkeypatch.setattr(domain, "DRAFTS_LISTED_MAX", 1)
    hidden_head = (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        f" revision, reach_removed) VALUES ('{ORG}', '{NS}', 'h.md', 'text', [], 7, 2,"
        f" ['{ENTRY}'])"
    )
    kept = (*_WORLD, hidden_head, _SERVED)
    answers = []
    worlds = (
        _kept(tmp_path / "with", *kept, _draft(HIDDEN, "h.md")),
        _kept(tmp_path / "without", *kept),
    )
    for ch in worlds:
        _on(monkeypatch, ch)
        drafts = await app.listed(ORG, actor=AGENT, mine=[NS], writer_namespaces=[NS])
        answers.append([(d.source_uri, d.state) for d in drafts])
    labelled, without = answers
    assert without == [("b.md", "open")]
    assert labelled == (without if unheld else [("h.md", "open")])


def _row(uri: str = "a.md", *, revision: int = 2) -> DocumentRow:
    """The live row at `uri`, carrying no removal."""
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=str(uuid.uuid5(uuid.NAMESPACE_URL, uri)),
        content="text",
        title="Plan",
        version=7,
        revision=revision,
        content_sha256="f" * 64,
        ingested_at=datetime(2026, 1, 2),
    )


def _publish_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a writer is served beside a named draft, which publishing it does: none."""

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def no_links(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(app.document_marks, "open_of_documents", nothing)
    monkeypatch.setattr(app.document_parses, "sections_of_many", nothing)
    monkeypatch.setattr(app.links_read.document_links, "of_documents", no_links)


@pytest.mark.document_drafts
@needs_clickhouse
async def test_knowledge_get_serves_no_draft_its_label_hides(
    unheld: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A writer who names the draft by `draft_id`, its author asking for its own (`mine`),
    and the drafts a writer is listed: for a reader its label leaves out, what the world
    without the draft serves."""
    _publish_reads(monkeypatch)
    answers = []
    for ch in _worlds(tmp_path):
        _on(monkeypatch, ch)
        named = await app.get_reads(
            ORG, NS, "a.md", mine=False, draft_id=HIDDEN, scope=await _scope()
        )
        served = await named.served(ORG, _row())
        monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
        own = await (
            await app.get_reads(ORG, NS, "a.md", mine=True, draft_id=None, scope=await _scope())
        ).served(ORG, _row())
        answers.append(
            (
                served.draft.content if served.draft is not None else None,
                [d.draft_id for d in served.drafts or []],
                own.your_draft.draft_id if own.your_draft is not None else None,
                own.draft.content if own.draft is not None else None,
            )
        )
    labelled, without = answers
    assert without == (None, [], None, None)
    if unheld:
        assert labelled == without
    else:
        assert labelled == ("their text", [HIDDEN], HIDDEN, "their text")


@pytest.mark.document_drafts
@needs_clickhouse
@pytest.mark.parametrize("recorded", ["", "carried"], ids=["unrecorded", "carried"])
async def test_a_draft_that_records_no_label_is_judged_by_the_address_while_it_holds_its_base(
    recorded: str, unheld: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Drafts that record no label of their own at an address whose row carries no
    removal: one open on the live revision and one rejected on it are served to every
    reader; one written over an older revision is served, outdated, only to a reader
    whose scope leaves out no row of the namespace, in the listing and in knowledge.get,
    as the world without it answers the reader left out of a row."""
    on_base = "00000000-0000-4000-8000-000000000003"
    rejected = "00000000-0000-4000-8000-000000000004"
    outdated = "00000000-0000-4000-8000-000000000005"
    kept = (
        *_WORLD,
        _draft(on_base, "a.md", recorded=recorded, age=30),
        _draft(rejected, "a.md", recorded=recorded, state="rejected", age=20),
    )
    old = _draft(outdated, "a.md", base=1, recorded=recorded, age=10)
    _publish_reads(monkeypatch)
    answers = []
    for ch in (_kept(tmp_path / "with", *kept, old), _kept(tmp_path / "without", *kept)):
        _on(monkeypatch, ch)
        listed = await app.listed(ORG, actor=AGENT, mine=[NS], writer_namespaces=[NS])
        got = await (
            await app.get_reads(
                ORG, NS, "a.md", mine=False, draft_id=outdated, scope=await _scope()
            )
        ).served(ORG, _row())
        answers.append(
            (
                sorted((d.draft_id, d.state) for d in listed),
                sorted((d.draft_id, d.state) for d in got.drafts or []),
                got.draft is not None,
            )
        )
    with_old, without = answers
    served = [(on_base, "open"), (rejected, "rejected")]
    assert without == (served, served, False)
    if unheld:
        assert with_old == without
    else:
        everyone = sorted([*served, (outdated, "outdated")])
        assert with_old == (everyone, everyone, True)


@pytest.mark.document_drafts
@needs_clickhouse
@pytest.mark.parametrize("recorded", ["", "carried"], ids=["unrecorded", "carried"])
async def test_an_outdated_draft_that_records_no_label_takes_no_place_in_knowledge_gets_read(
    recorded: str, unheld: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """knowledge.get reads at most `_ROWS_MAX` drafts of one address. Fails when a draft
    that records no label of its own and no longer holds its base, which a reader whose
    scope leaves out a row of the namespace is not served, is read for that reader and
    dropped after the read: under a limit of one it then takes the place of the draft
    served beside it, so how many drafts the reader is served depends on one it is not."""
    monkeypatch.setattr(store, "_ROWS_MAX", 1)
    on_base = "00000000-0000-4000-8000-000000000003"
    outdated = "00000000-0000-4000-8000-000000000005"
    kept = (*_WORLD, _draft(on_base, "a.md", recorded=recorded, age=30))
    old = _draft(outdated, "a.md", base=1, recorded=recorded, age=10)
    _publish_reads(monkeypatch)
    answers = []
    for ch in (_kept(tmp_path / "with", *kept, old), _kept(tmp_path / "without", *kept)):
        _on(monkeypatch, ch)
        reads = await app.get_reads(
            ORG, NS, "a.md", mine=False, draft_id=None, scope=await _scope()
        )
        got = await reads.served(ORG, _row())
        answers.append([d.draft_id for d in got.drafts or []])
    with_old, without = answers
    assert without == [on_base]
    assert with_old == (without if unheld else [outdated])


def _labelled_row(**over: Any) -> domain.DraftRow:
    """The labelled draft as its store reads it: open on revision 2 of `a.md`."""
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": "a.md",
        "draft_id": HIDDEN,
        "agent": "ci-bot",
        "user_id": "-",
        "session_id": "s1",
        "actor": AGENT,
        "token_creator": "",
        "title": "Plan",
        "description": "",
        "content": "their text",
        "tags": (),
        "metadata": "{}",
        "source_class": "direct",
        "content_sha256": "a" * 64,
        "change_note": "",
        "base_revision": 2,
        "replaces": (),
        "derived_from": "",
        "state": "open",
        "state_note": "",
        "decided_by": "",
        "decided_channel": "",
        "decided_at": None,
        "published_revision": 0,
        "clears": (),
        "keeps_open": (),
        "anchor_commits": (),
        "created_at": datetime(2026, 1, 2),
        "updated_at": datetime(2026, 1, 2),
        "version": 1,
        "bytes": 10,
        "reach_removed": (ENTRY,),
        "label_recorded": "computed",
    }
    return domain.DraftRow(**(fields | over))


def _decide(decision: str) -> KnowledgeDraftDecideInput:
    return KnowledgeDraftDecideInput(
        org=ORG,
        namespace=NS,
        source_uri="a.md",
        draft_id=HIDDEN,
        decision=decision,  # type: ignore[arg-type]
        approved_sha256="b" * 64,  # not the draft's: a 409 would name its hash
        note="not this",
    )


@pytest.mark.document_drafts
@pytest.mark.parametrize("decision", ["publish", "reject"])
async def test_a_decision_on_a_draft_its_label_hides_answers_as_a_missing_draft(
    decision: str, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person its label leaves out who names the draft is answered as for an id no
    draft holds, before anything is decided; one who holds the entry decides it."""
    decided: list[str] = []

    async def act(input: KnowledgeDraftDecideInput, *_a: Any) -> str:
        decided.append(input.decision)
        return "decided"

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def head(*_a: Any, **_k: Any) -> DocumentRow:
        return _row()

    monkeypatch.setattr(provenance, "deciding_actor", lambda: PERSON)
    monkeypatch.setattr(document_rules, "require_person", lambda *_a, **_k: None)
    monkeypatch.setattr(field_masking, "mask_decision", nothing)
    monkeypatch.setattr(documents_repo, "get_one", head)
    monkeypatch.setattr(app, "_publish", act)
    monkeypatch.setattr(app, "_reject", act)
    refusals = []
    for draft in (_labelled_row(), None):

        async def get(*_a: Any, found: Any = draft, **_k: Any) -> Any:
            return found

        monkeypatch.setattr(store, "get", get)
        try:
            await app.handle_knowledge_draft_decide(_decide(decision))
        except NotFoundError as e:
            refusals.append(str(e))
        else:
            refusals.append("")
    labelled, without = refusals
    assert without == "no such draft"
    assert (labelled, decided) == ((without, []) if unheld else ("", [decision]))


@pytest.mark.document_drafts
async def test_under_the_claim_a_draft_whose_new_version_its_label_hides_answers_as_missing(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draft read again under the claim: a version written since with a label that
    leaves the person out answers as a draft erased since."""

    async def get(*_a: Any, **_k: Any) -> domain.DraftRow:
        return _labelled_row(version=2)

    async def head(*_a: Any, **_k: Any) -> DocumentRow:
        return _row()

    async def rows(*_a: Any, **_k: Any) -> list[domain.DraftRow]:
        return [_labelled_row(version=2)]

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(store, "of_document", rows)
    monkeypatch.setattr(documents_repo, "get_one", head)
    if unheld:
        with pytest.raises(NotFoundError, match="no such draft"):
            await app._claimed_reads(_decide("reject"))
    else:
        draft, prior, _, scope = await app._claimed_reads(_decide("reject"))
        assert (draft.version, prior, scope) == (2, _row(), None)


def _deciding(monkeypatch: pytest.MonkeyPatch, decided: list[str]) -> None:
    """PERSON decides; a publish or reject that gets past the reads is noted in `decided`
    and answers nothing more."""

    async def act(input: KnowledgeDraftDecideInput, *_a: Any) -> str:
        decided.append(input.decision)
        return "decided"

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(provenance, "deciding_actor", lambda: PERSON)
    monkeypatch.setattr(document_rules, "require_person", lambda *_a, **_k: None)
    monkeypatch.setattr(field_masking, "mask_decision", nothing)
    monkeypatch.setattr(app, "_publish", act)
    monkeypatch.setattr(app, "_reject", act)


@pytest.mark.document_drafts
@pytest.mark.parametrize(
    ("draft", "revision"),
    [
        (_labelled_row(label_recorded="carried", reach_removed=()), 2),
        (_labelled_row(reach_removed=()), 3),
    ],
    ids=["carried-on-its-base", "computed-outdated"],
)
async def test_a_decision_at_an_address_whose_live_row_is_hidden_answers_as_a_missing_draft(
    draft: domain.DraftRow, revision: int, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live row at the draft's address carries ENTRY: the revision a carried draft
    was written over, or a newer one that outdated a draft whose own label carries no
    removal. Fails when a person left out of that row decides the draft, whose label alone
    would serve it, so the answer names the revision of a row they are not served; one
    who holds ENTRY decides it."""
    decided: list[str] = []
    _deciding(monkeypatch, decided)
    hidden = _row(revision=revision).model_copy(update={"reach_removed": [ENTRY]})

    async def get(*_a: Any, **_k: Any) -> domain.DraftRow:
        return draft

    async def head(*_a: Any, **_k: Any) -> DocumentRow:
        return hidden

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(documents_repo, "get_one", head)
    if unheld:
        with pytest.raises(NotFoundError, match="no such draft"):
            await app.handle_knowledge_draft_decide(_decide("reject"))
        assert decided == []
    else:
        await app.handle_knowledge_draft_decide(_decide("reject"))
        assert decided == ["reject"]


@pytest.mark.document_drafts
@needs_clickhouse
async def test_a_hidden_draft_and_an_unknown_id_send_the_same_statements_and_hold_the_figures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A person left out of ENTRY names the draft its label hides, then an id no draft
    holds. Fails when the two answers differ in the statements sent or in whether the
    request's store figures are held back: the ledger row (`out_ch_statements`,
    `read_bytes`) and the latency would tell the hidden draft from a missing one."""
    _install(True)
    decided: list[str] = []
    _deciding(monkeypatch, decided)
    ch = _kept(tmp_path / "world", *_WORLD, _SERVED, _LABELLED)
    _on(monkeypatch, ch)
    sent: list[tuple[str, tuple[str, ...]]] = []
    read = ch.query_all

    async def recorded(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        sent.append((sql, tuple(sorted(params or {}))))
        return await read(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", recorded)
    answers = []
    for draft_id in (HIDDEN, str(uuid.uuid4())):
        sent.clear()
        with request_work.bind(request_work.RequestWork()):
            with pytest.raises(NotFoundError) as e:
                await app.handle_knowledge_draft_decide(
                    _decide("reject").model_copy(update={"draft_id": draft_id})
                )
            answers.append((str(e.value), sorted(sent), request_work.store_parts_withheld()))
    hidden, unknown = answers
    assert hidden == unknown and decided == []
    assert unknown[0] == "no such draft" and len(unknown[1]) == 2 and unknown[2]


@pytest.mark.document_drafts
async def test_a_publish_answers_only_the_outdated_drafts_the_person_is_served(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person publishes a draft beside two other open drafts of the address, one whose
    label carries ENTRY. Fails when the answer's `outdated_drafts` names that draft to a
    person left out of ENTRY, whose review of the publish (`knowledge.get`) lists only the
    other; one who holds ENTRY is answered both."""
    from server.knowledge.app import writes
    from server.knowledge.app.anchoring import AnchorOutcome

    published = "00000000-0000-4000-8000-000000000009"
    draft = _labelled_row(draft_id=published, reach_removed=())
    beside = _labelled_row(draft_id=SHOWN, reach_removed=())
    rows = [draft, beside, _labelled_row()]

    async def get(*_a: Any, **_k: Any) -> domain.DraftRow:
        return draft

    async def head(*_a: Any, **_k: Any) -> DocumentRow:
        return _row()

    async def of_document(*_a: Any, **_k: Any) -> list[domain.DraftRow]:
        return rows

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def prepared(*_a: Any, **_k: Any) -> tuple[Any, None]:
        return SimpleNamespace(), None

    async def commit(*_a: Any, **_k: Any) -> writes.CommitResult:
        return writes.CommitResult(3, 10, "d", [], AnchorOutcome())

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(store, "of_document", of_document)
    monkeypatch.setattr(store, "insert", nothing)
    monkeypatch.setattr(documents_repo, "get_one", head)
    monkeypatch.setattr(app, "_prepared", prepared)
    monkeypatch.setattr(app, "_record_label", nothing)
    monkeypatch.setattr(app, "_record", nothing)
    monkeypatch.setattr(writes, "commit_text", commit)
    publish = _decide("publish").model_copy(
        update={"draft_id": published, "approved_sha256": draft.content_sha256}
    )
    out = await app._publish_claimed(publish, None, PERSON, "http")
    assert (out.outcome, out.revision) == ("published", 3)
    assert sorted(out.outdated_drafts) == ([SHOWN] if unheld else [HIDDEN, SHOWN])


@pytest.mark.document_drafts
@needs_clickhouse
@pytest.mark.parametrize("recorded", ["", "carried"], ids=["unrecorded", "carried"])
async def test_my_drafts_keeps_no_document_by_an_outdated_draft_that_records_no_label(
    recorded: str, unheld: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """knowledge.list's `my_drafts` for AGENT, whose draft of `a.md` records no label of its
    own and was written over revision 1, which the address no longer holds, while its draft
    of `b.md` is open on the live revision. Fails when the term keeps `a.md` for a reader
    left out of a row of the namespace, who is not served that draft, or drops `b.md`; a
    reader left out of no row keeps both."""
    world = (
        *_WORLD,
        _draft(HIDDEN, "a.md", base=1, recorded=recorded),
        _draft(SHOWN, "b.md", recorded=recorded),
    )
    ch = _kept(tmp_path / "world", *world)
    _on(monkeypatch, ch)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    mine = await app.list_selection(ORG, [NS], has_open_draft=False, my_drafts=True)
    assert mine is not None
    params: dict[str, Any] = {}
    term = mine.term(ORG, params)
    rows = await ch.query_all(
        "SELECT source_uri FROM loom.documents FINAL WHERE org = 'o' AND namespace = 'ns'"
        f" AND {term} ORDER BY source_uri",
        params,
    )
    assert [r["source_uri"] for r in rows] == (["b.md"] if unheld else ["a.md", "b.md"])


@pytest.mark.document_drafts
@pytest.mark.parametrize(
    ("draft", "live", "served"),
    [
        # recorded: by its label alone, whatever the head
        (_labelled_row(), domain.Live(True, 2), False),
        (_labelled_row(), domain.Live(True, 3), False),
        (_labelled_row(reach_removed=()), domain.Live(True, 3), True),
        # none recorded: by the address while it holds its base, a decided one too
        (_labelled_row(label_recorded="", reach_removed=()), domain.Live(True, 2), True),
        (
            _labelled_row(label_recorded="carried", reach_removed=(), state="rejected"),
            domain.Live(True, 2),
            True,
        ),
        (_labelled_row(label_recorded="", reach_removed=()), domain.Live(True, 3), False),
        (_labelled_row(label_recorded="", reach_removed=()), domain.Live(False, 0), False),
        (
            _labelled_row(label_recorded="", reach_removed=(), base_revision=0, replaces=("x",)),
            domain.Live(False, 0),
            True,
        ),
    ],
)
def test_a_draft_is_served_by_its_recorded_label_else_by_the_address_it_still_holds(
    draft: domain.DraftRow, live: domain.Live, served: bool
) -> None:
    """`drafts.label_served` for a reader left out of ENTRY in NS; a reader left out of
    no row there is served every one."""
    scope = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
    assert domain.label_served(draft, live, scope) is served
    assert domain.label_served(draft, live, LabelScope(targets=(NS,), unheld={}))


# The tables the erasure step reads or deletes for one reached namespace, and those its
# count of the rows a scoped plan leaves reads, with the drafts, the documents and the wait
# rows a hold leaves.
_ERASURE_TABLES = sorted(
    {
        *steps_labels.REACH_TABLES,
        *(table for family in steps_labels.FAMILIES for table, _ in family.deletes()),
        *steps_labels._OUTSIDE_TABLES,
        steps_labels.CHANGE_REQUESTS,
        "loom.document_drafts",
        "loom.documents",
        "loom.erasure_hold_waits",
    }
)


def _draft_version(
    draft_id: str, uri: str, v: int, entries: tuple[str, ...], *, ns: str = NS, set_id: int = 0
) -> str:
    """Version `v` of a draft by AGENT of `uri` in `ns`, recording a label of the set
    `set_id` with the removals `entries`."""
    return (
        "INSERT INTO loom.document_drafts (org, namespace, source_uri, draft_id, actor,"
        " content, content_sha256, base_revision, state, created_at, updated_at, version,"
        f" label_set_id, reach_removed, label_recorded) VALUES ('{ORG}', '{ns}', '{uri}',"
        f" '{draft_id}', '{AGENT}', 'text {v}', '', 2, 'open', now64(3), now64(3), {v},"
        f" {set_id}, {list(entries)}, 'computed')"
    )


def _erasure_world(path: Path, *rows: str) -> KeptCH:
    """The tables of `_ERASURE_TABLES`, holding `rows`."""
    return KeptCH(
        path, *(ddl_less_vector_codec(t.removeprefix("loom.")) for t in _ERASURE_TABLES), *rows
    )


def _deleting(ch: KeptCH, deleted: dict[str, int]) -> Any:
    """`delete_scoped` over `ch`: the rows the scope holds counted into `deleted` by
    table, then deleted."""

    async def delete_scoped(
        table: str, *, org: str, scope_where: str, params: Any, **_: Any
    ) -> int:
        where = f"org = {{org:String}} AND {scope_where}"
        (row,) = await ch.query_all(
            f"SELECT count() AS n FROM {table} WHERE {where}", {"org": org, **params}
        )
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        deleted[table] = deleted.get(table, 0) + int(row["n"])
        return int(row["n"])

    return delete_scoped


@needs_clickhouse
async def test_on_the_real_tables_the_step_takes_each_reached_draft_and_the_release_a_held_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The erasure step of the label namespace `r` over NS, at its documents and drafts
    (`label_reach._erase_documents_of`), then the release of the wait rows it left
    (`release_reached`) once no hold covers `held.md`. A draft with a version that carries
    a removal naming `r` goes with every stored version, an older one that carries none
    too; one at the held address stays while the hold does, named on that address's wait
    row, and the release takes it; a draft that carries no such removal stays through
    both. A merge may have kept a draft's newest version alone: the step counts the
    versions it found stored. Fails on a step that leaves a reached draft, or that names a
    held one on no wait row, which no release takes: its text and the erased
    incarnation's removal would outlive the hold."""
    from server.erasure.app import label_reach
    from server.erasure.store import hold_waits as waits_store
    from server.knowledge.app import legal_holds
    from server.memory.app import labels

    reached_ids = [f"00000000-0000-4000-8000-00000000001{i}" for i in range(2)]
    held, plain = (f"00000000-0000-4000-8000-00000000002{i}" for i in range(2))
    ch = _erasure_world(
        tmp_path,
        _draft_version(reached_ids[0], "a.md", 1, ()),
        _draft_version(reached_ids[0], "a.md", 2, (ENTRY,)),
        _draft_version(reached_ids[1], "b.md", 1, (ENTRY,)),
        _draft_version(held, "held.md", 1, (ENTRY,)),
        _draft_version(plain, "c.md", 1, ("s#0:default_label",)),
    )
    holds = {"held.md": (1,)}

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {u: holds[u] for u in uris if u in holds}

    async def left() -> dict[str, int]:
        rows = await ch.query_all(
            "SELECT toString(draft_id) AS d, count() AS n FROM loom.document_drafts"
            " GROUP BY d ORDER BY d"
        )
        return {r["d"]: int(r["n"]) for r in rows}

    for module in (steps_labels, waits_store):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    deleted: dict[str, int] = {}
    monkeypatch.setattr(steps_labels, "delete_scoped", _deleting(ch, deleted))
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    erasure_id = str(uuid.uuid4())
    reached = labels.Reached((), (ENTRY,))
    erased, waiting = await label_reach._erase_documents_of(
        ORG, erasure_id, NS, reached, [0], "req-1"
    )
    assert await left() == {held: 1, plain: 1}
    assert erased == deleted.get(steps_labels.DRAFTS, 0) >= len(reached_ids)
    assert waiting == {}

    holds.clear()
    rows = list((await waits_store.stored_rows(ORG, NS, erasure_id, ["held.md"])).values())
    await label_reach.release_reached(
        ORG, NS, [str(r["source_uri"]) for r in rows], erasure_id=erasure_id, rows=rows
    )
    assert await left() == {plain: 1}
    assert [(r["scope_type"], r["decision_keys"], r["reference"]) for r in rows] == [
        (label_reach.DRAFT_WAIT_SCOPE, [f"draft:{held}"], "req-1")
    ]
    # A plan that admits no row of the namespace's own label takes none.
    assert await steps_labels.reached_drafts(ORG, NS, (), (ENTRY,), [7], ch=ch) == {}


@needs_clickhouse
async def test_on_the_real_tables_a_held_document_and_its_drafts_wait_on_a_drafts_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The erasure step of the label namespace `r` over NS at `held.md`, an address a hold
    covers that stores a reached document version and a reached draft: the document steps
    leave the held document (`hold_waits.run_page`), and the address's one wait row, as
    `record_waits` merges it in the table, names the version and the draft. Fails when
    that row is a `label_reached` row: a build whose release knows no draft runs that
    scope type and takes the versions alone, so the draft would outlive the hold with the
    erased incarnation's removal. The release then takes the draft and the document."""
    from server.erasure.app import hold_waits, label_reach
    from server.erasure.store import hold_waits as waits_store
    from server.knowledge.app import legal_holds
    from server.memory.app import labels

    draft = "00000000-0000-4000-8000-000000000031"
    ch = _erasure_world(
        tmp_path,
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, revision,"
        f" reach_removed) VALUES ('{ORG}', '{NS}', 'held.md', 'text', 3, 2, ['{ENTRY}'])",
        _draft_version(draft, "held.md", 1, (ENTRY,)),
    )
    holds = {"held.md": (1,)}
    paged: list[list[str]] = []

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {u: holds[u] for u in uris if u in holds}

    async def run_page(org: str, ns: str, uris: Any, **_: Any) -> list[str]:
        paged.append(list(uris))
        return [u for u in uris if u in holds]

    async def drafts_left() -> int:
        (row,) = await ch.query_all("SELECT count() AS n FROM loom.document_drafts")
        return int(row["n"])

    for module in (steps_labels, waits_store):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    monkeypatch.setattr(steps_labels, "delete_scoped", _deleting(ch, {}))
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(hold_waits, "run_page", run_page)
    erasure_id = str(uuid.uuid4())
    reached = labels.Reached((), (ENTRY,))
    erased, waiting = await label_reach._erase_documents_of(
        ORG, erasure_id, NS, reached, [0], "req-1"
    )
    rows = list((await waits_store.stored_rows(ORG, NS, erasure_id, ["held.md"])).values())
    assert [(r["scope_type"], r["decision_keys"], r["reference"]) for r in rows] == [
        ("label_reached_drafts", [f"draft:{draft}", "version:3"], "req-1")
    ]
    assert (erased, waiting, await drafts_left()) == (0, {"held.md": (3,)}, 1)

    holds.clear()
    await label_reach.release_reached(ORG, NS, ["held.md"], erasure_id=erasure_id, rows=rows)
    assert await drafts_left() == 0
    assert paged == [["held.md"], ["held.md"]]


@needs_clickhouse
async def test_on_the_real_tables_a_scoped_plan_counts_the_reached_drafts_it_leaves(
    tmp_path: Path,
) -> None:
    """`count_outside` over every table it counts: a reached draft of a label set the plan
    does not admit is counted once, whatever versions it stores; one the plan admits, one
    that carries no removal of the erased name, and none in a derived shadow, which stores
    no draft, are not. Fails when the count leaves the drafts out, so the receipt's
    `derived_outside_scope` answers fewer rows than the erasure left."""
    shadow = naming.shadow_of(NS)
    ch = _erasure_world(
        tmp_path,
        _draft_version(HIDDEN, "a.md", 1, (ENTRY,), set_id=5),
        _draft_version(HIDDEN, "a.md", 2, (ENTRY,), set_id=5),
        _draft_version(SHOWN, "b.md", 1, (ENTRY,)),
        _draft_version(SHOWN, "c.md", 1, ("s#0:default_label",), set_id=5),
        _draft_version(HIDDEN, "a.md", 1, (ENTRY,), ns=shadow, set_id=5),
    )
    assert await steps_labels.count_outside(ORG, NS, (), (ENTRY,), [0], ch=ch) == 1
    assert await steps_labels.count_outside(ORG, NS, (), (ENTRY,), [0, 5], ch=ch) == 0
    assert await steps_labels.count_outside(ORG, shadow, (), (ENTRY,), [0], ch=ch) == 0


@needs_clickhouse
async def test_on_the_real_tables_a_target_outside_the_plan_counts_each_reached_draft(
    tmp_path: Path,
) -> None:
    """`count_outside` for a target the plan leaves whole (`admitted` empty), whose drafts
    carry set 0 as the drafts write stores them: each draft that carries a removal of the
    erased name is counted once, whatever versions it stores, one whose removals do not
    name it is not. Fails when the count reads no draft there, or counts a draft by each
    version it stores, or whatever it carries, so the receipt's `derived_outside_scope`
    answers otherwise than the drafts the erasure left."""
    other = "00000000-0000-4000-8000-000000000003"
    ch = _erasure_world(
        tmp_path,
        _draft_version(HIDDEN, "a.md", 1, (ENTRY,)),
        _draft_version(HIDDEN, "a.md", 2, (ENTRY,)),
        _draft_version(SHOWN, "b.md", 1, ("s#0:default_label", ENTRY)),
        _draft_version(other, "c.md", 1, ("s#0:default_label",)),
    )
    assert await steps_labels.count_outside(ORG, NS, (), (ENTRY,), [], ch=ch) == 2

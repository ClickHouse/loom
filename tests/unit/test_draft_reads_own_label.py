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
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import NotFoundError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.app import copy_freshness, document_rules, field_masking
from server.knowledge.app import drafts as app
from server.knowledge.domain import drafts as domain
from server.knowledge.store import document_drafts as store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import provenance
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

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
        named = await app.get_reads(ORG, NS, "a.md", mine=False, draft_id=HIDDEN)
        served = await named.served(ORG, _row())
        monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
        own = await (await app.get_reads(ORG, NS, "a.md", mine=True, draft_id=None)).served(
            ORG, _row()
        )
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
        got = await (await app.get_reads(ORG, NS, "a.md", mine=False, draft_id=outdated)).served(
            ORG, _row()
        )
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
        draft, prior, _ = await app._claimed_reads(_decide("reject"))
        assert (draft.version, prior) == (2, _row())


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


@needs_clickhouse
async def test_on_the_real_tables_an_erasure_takes_each_reached_draft_whole_but_a_held_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure of the label namespace `r` reaches a draft with a version that carries a
    removal naming it: every stored version of each goes, an older one that carries none
    too, but at an address a hold covers, which stays uncounted; a draft that carries no
    such removal stays. A merge may have kept a draft's newest version alone: the count is
    of the versions stored."""
    from server.erasure.app import label_reach
    from server.erasure.store import steps_labels
    from server.knowledge.app import legal_holds
    from server.memory.app import labels

    def version(draft_id: str, uri: str, v: int, entries: tuple[str, ...]) -> str:
        return (
            "INSERT INTO loom.document_drafts (org, namespace, source_uri, draft_id, actor,"
            " content, content_sha256, base_revision, state, created_at, updated_at, version,"
            f" reach_removed, label_recorded) VALUES ('{ORG}', '{NS}', '{uri}', '{draft_id}',"
            f" '{AGENT}', 'text {v}', '', 2, 'open', now64(3), now64(3), {v}, {list(entries)},"
            " 'computed')"
        )

    reached_ids = [f"00000000-0000-4000-8000-00000000001{i}" for i in range(2)]
    held, plain = (f"00000000-0000-4000-8000-00000000002{i}" for i in range(2))
    ch = KeptCH(
        tmp_path,
        ddl("document_drafts"),
        version(reached_ids[0], "a.md", 1, ()),
        version(reached_ids[0], "a.md", 2, (ENTRY,)),
        version(reached_ids[1], "b.md", 1, (ENTRY,)),
        version(held, "held.md", 1, (ENTRY,)),
        version(plain, "c.md", 1, ("s#0:default_label",)),
    )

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
        return int(row["n"])

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {u: (1,) for u in uris if u == "held.md"}

    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    reached = labels.Reached((), (ENTRY,))
    (stored,) = await ch.query_all(
        "SELECT count() AS n FROM loom.document_drafts WHERE draft_id IN {ids:Array(UUID)}",
        {"ids": reached_ids},
    )
    erased = await label_reach._erase_drafts(ORG, NS, reached, [0])
    left = await ch.query_all(
        "SELECT toString(draft_id) AS d, count() AS n FROM loom.document_drafts"
        " GROUP BY d ORDER BY d"
    )
    assert erased == int(stored["n"]) > 0
    assert {r["d"]: int(r["n"]) for r in left} == {held: 1, plain: 1}
    # A plan that admits no row of the namespace's own label takes none.
    assert await steps_labels.reached_drafts(ORG, NS, (), (ENTRY,), [7], ch=ch) == {}

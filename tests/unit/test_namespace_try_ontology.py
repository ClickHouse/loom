# ruff: noqa: F811 — the table and refs fixtures are imported and named in signatures
"""namespace.try_ontology: the block a prompt, then a read of a file, would give an agent,
with what the prompt names but does not deliver and why; and with `entry` the line of
one term as an edit would leave it, checked as a register checks it and saved nowhere."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.code.app.repo_scope import Repository
from server.core.errors import BackendUnavailableError, ValidationError
from server.identity.api.models_ontology_try import (
    NamespaceTryOntologyInput,
    NamespaceTryOntologyOutput,
)
from server.identity.app import code_refs
from server.identity.app import namespace_ontology_try as try_op
from server.identity.app import vocabulary as voc
from server.identity.domain import vocabulary_render as render
from server.identity.store import ontology as store
from server.identity.store import ontology_refs as refs_store
from server.settings import settings
from tests.unit.ontology_refs_fake import row
from tests.unit.test_namespace_ontology import (  # noqa: F401 — the fixtures
    READ,
    SEED_DEFAULTS,
    Ontology,
    RefRows,
    Refs,
    _stored,
    admin,
    ref_rows,
    refs,
    table,
)

OTHER = "cccccccccc"  # a second repository the caller reads
BILLING = Repository(READ, "acme/billing", "cns")
INVOICE_LINE = (
    "invoice — A bill sent to a customer. Notes: Totals exclude tax. "
    "Code: acme/billing:models/invoice.py#Invoice"
)


def _row(name: str, kind: str = "entity_type", **fields: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "name": name,
        "status": "accepted",
        "aliases": [],
        "transitive": False,
        "usage_notes": "",
        "code_refs": [],
        "description": "",
        **fields,
    }


ROWS = [
    _row("customer", aliases=["buyer", "client"], usage_notes="Excludes test accounts."),
    _row(
        "invoice",
        description="A bill sent to a customer.",
        usage_notes="Totals exclude tax.",
        code_refs=[f"{READ}:models/invoice.py#Invoice"],
    ),
    _row("order", usage_notes="One per checkout.", code_refs=[f"{READ}:models/invoice.py"]),
]


class Vocabulary:
    """The vocabulary cache's two reads, and the repositories the caller reads; `present`
    None fails the presence read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.present: bool | None = True
        self.rows: list[dict[str, Any]] = list(ROWS)
        self.reads = 0
        self.namespace_repositories = [BILLING]
        monkeypatch.setattr(settings, "vocabulary_section_tokens", 250)
        monkeypatch.setattr(store, "any_vocabulary", self._any)
        monkeypatch.setattr(store, "read_vocabulary", self._read)
        self.states: list[dict[str, Any]] = []  # the refs' live rows
        monkeypatch.setattr(refs_store, "delivery_states", self._states)
        monkeypatch.setattr(voc, "repositories_by_id", lambda org: {READ: BILLING})
        monkeypatch.setattr(voc, "readable_repo_ids", self._readable)
        monkeypatch.setattr(code_refs, "readable_repo_ids", self._readable)
        monkeypatch.setattr(code_refs, "namespace_repositories", self._namespace_repositories)
        monkeypatch.setattr(code_refs, "repositories_by_id", lambda org: {READ: BILLING})
        monkeypatch.setattr(code_refs, "readable_repository", self._readable_repository)

    async def _any(self, org: str, namespace: str) -> bool:
        self.reads += 1
        if self.present is None:
            raise RuntimeError("ClickHouse is down")
        return self.present

    async def _read(self, org: str, namespace: str, *, chars: int, cap: int) -> list[Any]:
        self.reads += 1
        return [{**r, "total": len(self.rows)} for r in self.rows[:cap]]

    async def _states(self, org: str, namespace: str) -> list[dict[str, Any]]:
        return self.states

    async def _readable(self, org: str, ids: Any) -> frozenset[str]:
        return frozenset(i for i in ids if i in (READ, OTHER))

    async def _namespace_repositories(self, org: str, namespace: str) -> list[Repository]:
        return self.namespace_repositories

    async def _readable_repository(self, org: str, *, repo: str, namespace: str) -> Any:
        return NS(repository=BILLING) if repo in ("acme/billing", f"repo:{READ}") else None


@pytest.fixture
def vocab(monkeypatch: pytest.MonkeyPatch) -> Vocabulary:
    return Vocabulary(monkeypatch)


async def _try(**fields: Any) -> NamespaceTryOntologyOutput:
    body = {"org": "acme", "namespace": "eng", **fields}
    return await try_op.handle_namespace_try_ontology(NamespaceTryOntologyInput(**body))


async def test_a_prompt_gets_the_block_an_agent_reads(vocab: Vocabulary) -> None:
    out = await _try(prompt="How is an invoice sent to a buyer?")
    assert [(m.id, m.name, m.why) for m in out.matched] == [
        ("entity_type/invoice", "invoice", "name"),
        ("entity_type/customer", "customer", "alias:buyer"),
    ]
    lines = [INVOICE_LINE, "customer. Notes: Excludes test accounts."]
    assert [m.line for m in out.matched] == lines
    assert out.text == render.joined(lines) and out.tokens == render.shown_tokens(out.text)
    assert [m.tokens for m in out.matched] == [render.shown_tokens(t) for t in lines]
    assert (out.enabled, out.entries, out.capped, out.budget_tokens) == (True, 3, 0, 250)
    assert out.skipped == [] and out.preview is None and out.file_matched == []


async def test_what_a_prompt_names_but_does_not_deliver_is_listed_with_why(
    vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `order` alone is one common word: prose does not match it
    guarded = await _try(prompt="put the order in")
    assert guarded.matched == [] and guarded.text == ""
    [skip] = guarded.skipped
    assert (skip.id, skip.reason, skip.why, skip.code_only) == (
        "entity_type/order",
        "common_word_guard",
        "name",
        True,
    )
    assert [m.id for m in (await _try(prompt="put the `order` in")).matched] == [
        "entity_type/order"
    ]
    # `client` is one: the term matches by its other names, and the skip says so
    [alias] = (await _try(prompt="a client asks")).skipped
    assert (alias.id, alias.reason, alias.why, alias.code_only) == (
        "entity_type/customer",
        "common_word_guard",
        "alias:client",
        False,
    )
    # past the five a prompt delivers, then a line the budget does not hold
    vocab.rows = [_row(f"term{i}", usage_notes="Notes.") for i in range(7)]
    voc.forget("acme", "eng")
    many = await _try(prompt=" ".join(f"term{i}" for i in range(7)))
    assert [m.id for m in many.matched] == [f"entity_type/term{i}" for i in range(5)]
    assert [(s.id, s.reason) for s in many.skipped] == [
        ("entity_type/term5", "entry_cap"),
        ("entity_type/term6", "entry_cap"),
    ]
    vocab.rows = [_row("ledger", usage_notes="x" * 300), _row("refund", usage_notes="Partial.")]
    voc.forget("acme", "eng")
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 80)
    tight = await _try(prompt="a ledger refund")
    assert [m.id for m in tight.matched] == ["entity_type/refund"]
    assert [(s.id, s.reason) for s in tight.skipped] == [("entity_type/ledger", "over_budget")]
    assert tight.budget_tokens == 80 and tight.tokens <= 80


async def test_a_setting_under_80_tries_within_the_80_tokens_a_pack_gives_the_section(
    vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 50)
    vocab.rows = [_row("ledger", usage_notes="Posted nightly. " * 8)]
    out = await _try(prompt="why is the ledger off")
    assert out.budget_tokens == 80 and [m.id for m in out.matched] == ["entity_type/ledger"]
    assert 50 < out.tokens <= 80 and out.skipped == []


async def test_a_term_the_session_holds_is_neither_delivered_nor_skipped(
    vocab: Vocabulary,
) -> None:
    out = await _try(
        prompt="the invoice of a buyer and the order",
        seen=["entity_type/invoice", "entity_type/order"],
    )
    assert [m.id for m in out.matched] == ["entity_type/customer"] and out.skipped == []


async def test_a_file_read_gets_the_lines_of_the_terms_whose_refs_point_at_it(
    vocab: Vocabulary,
) -> None:
    out = await _try(prompt="an invoice", file_path="/models/./invoice.py")
    assert [m.id for m in out.matched] == ["entity_type/invoice"]
    # the prompt's block delivered `invoice`; the file adds `order`, without a Code part
    assert [(m.id, m.why, m.line) for m in out.file_matched] == [
        ("entity_type/order", "file", "order. Notes: One per checkout.")
    ]
    assert out.file_text == render.joined(["order. Notes: One per checkout."])
    assert out.file_tokens == render.shown_tokens(out.file_text)
    alone = await _try(file_path="models/invoice.py", repo="acme/billing")
    assert [m.id for m in alone.file_matched] == ["entity_type/invoice", "entity_type/order"]
    assert alone.matched == [] and alone.text == ""
    assert "Code:" not in alone.file_text


async def test_a_file_needs_one_repository_the_caller_reads(vocab: Vocabulary) -> None:
    vocab.namespace_repositories = [BILLING, Repository(OTHER, "acme/web", "cns")]
    with pytest.raises(ValidationError) as refused:
        await _try(file_path="models/invoice.py")
    assert refused.value.extra["reason"] == "ref_repository_required"
    assert refused.value.extra["field"] == "file_path"
    assert refused.value.message == (
        "No repository named for 'models/invoice.py', and this namespace does not have "
        "exactly one you can read; choose one: 'acme/billing', 'acme/web'."
    )
    vocab.namespace_repositories = []
    with pytest.raises(ValidationError) as none:
        await _try(file_path="models/invoice.py")
    assert none.value.message.endswith("you can read; choose one.")
    with pytest.raises(ValidationError) as unknown:
        await _try(file_path="models/invoice.py", repo="acme/secret")
    assert (unknown.value.extra["reason"], unknown.value.extra["field"]) == (
        "ref_repository_unknown",
        "repo",
    )
    assert unknown.value.message == (
        "No repository 'acme/secret' that you can read; choose another."
    )


async def test_delivery_off_answers_without_a_read(
    vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 0)
    out = await _try(prompt="an invoice")
    assert out == NamespaceTryOntologyOutput(enabled=False) and vocab.reads == 0


async def test_a_namespace_without_vocabulary_delivers_nothing(vocab: Vocabulary) -> None:
    vocab.present = False
    out = await _try(prompt="an invoice")
    assert out == NamespaceTryOntologyOutput(enabled=True, budget_tokens=250)


async def test_an_unread_vocabulary_is_a_503_never_an_empty_block(vocab: Vocabulary) -> None:
    vocab.present = None
    with pytest.raises(BackendUnavailableError) as unread:
        await _try(prompt="an invoice")
    assert unread.value.extra["reason"] == "vocabulary_unread"


async def test_the_entry_cap_is_counted(vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vocabulary_entries_max", 2)
    out = await _try(prompt="the order")
    assert (out.entries, out.capped) == (2, 1)
    assert out.matched == [] and out.skipped == []  # `order` is past the cap


# The preview of one entry: rendered from the request over the stored row, never saved.


@pytest.fixture
def stored(table: Ontology, refs: Refs, vocab: Vocabulary) -> Ontology:
    return table


async def _preview(**entry: Any) -> Any:
    out = await _try(entry={"kind": "entity_type", "name": "invoice", **entry})
    assert out.matched == [] and out.text == ""
    return out


async def test_a_preview_renders_the_edit_over_the_stored_entry(stored: Ontology) -> None:
    await stored.ch.insert(
        "loom.namespace_ontology",
        [_stored("invoice", kind="entity_type", description="A bill sent to a customer.")],
    )
    out = await _preview(
        usage_notes="Totals exclude tax.", code_refs=["acme/billing:models/invoice.py#Invoice"]
    )
    p = out.preview
    assert p is not None and (out.enabled, out.budget_tokens) == (True, 250)
    assert (p.line, p.code, p.tokens) == (INVOICE_LINE, "full", render.shown_tokens(INVOICE_LINE))
    file_line = "invoice — A bill sent to a customer. Notes: Totals exclude tax."
    assert (p.file_line, p.file_tokens) == (file_line, render.shown_tokens(file_line))
    assert (p.delivered, p.why, p.code_only) == (True, "", False)
    assert p.code_refs == ["acme/billing:models/invoice.py#Invoice"]
    assert p.code_refs_declared == [f"{READ}:models/invoice.py#Invoice"]
    assert stored.ch.inserted("namespace_ontology") == [stored.final()[0]]  # nothing written


async def test_a_preview_shows_a_kept_ref_as_its_live_row_reads_it(
    stored: Ontology, ref_rows: RefRows
) -> None:
    """Fails when the preview of an edit to a term whose code changed shows the declared
    place and no marker, a line agents are not given."""
    declared = f"{READ}:models/invoice.py#Invoice"
    await stored.ch.insert(
        "loom.namespace_ontology",
        [
            _stored(
                "invoice",
                kind="entity_type",
                description="A bill sent to a customer.",
                code_refs=[declared],
            )
        ],
    )
    changed = {"path": "models/bills.py", "shown_state": "changed", "change_kind": "members"}
    ref_rows.put(row(declared, kind="entity_type", name="invoice", **changed))
    p = (await _preview(usage_notes="Totals exclude tax.")).preview
    assert p is not None and p.line == (
        "invoice — A bill sent to a customer. Notes: Totals exclude tax. Code: "
        "acme/billing:models/bills.py#Invoice [possibly stale: Invoice changed since this "
        "was accepted; read the code before relying on it]"
    )


async def test_a_preview_gives_the_code_part_as_the_budget_holds_it(
    stored: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = [f"acme/billing:server/billing/models/invoice{i}.py#InvoiceRecord" for i in range(3)]
    notes = "Totals exclude tax, shipping and refunds."
    assert (await _preview(usage_notes=notes, code_refs=sent)).preview.code == "full"
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 80)
    p = (await _preview(usage_notes=notes, code_refs=sent)).preview
    assert p.code == "count" and "Code: 3 refs; read them with loom_op" in p.line
    none = (await _preview(usage_notes="Notes.")).preview
    assert none.code == "none" and "Code:" not in none.line


# Refs whose count form is shorter than the full one.
LONG_REFS = [f"server/billing/models/invoice{i}.py#InvoiceRecord" for i in range(3)]


async def test_a_preview_takes_the_code_form_the_prompt_block_prints(
    stored: Ontology, vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block of 4B+1 shown characters is over B tokens, though `tokens_of` floors it to
    B: the preview gives the count form, as the block a prompt gets does."""
    sent = [f"acme/billing:{r}" for r in LONG_REFS]
    full = (await _preview(usage_notes="x", code_refs=sent)).preview.line
    notes = "x" * (80 * 4 + 1 - render.shown_chars(render.joined([full])) + 1)
    p = (await _preview(usage_notes=notes, code_refs=sent)).preview
    assert p.code == "full" and render.shown_chars(render.joined([p.line])) == 80 * 4 + 1
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 80)
    p = (await _preview(usage_notes=notes, code_refs=sent)).preview
    assert (p.code, p.delivered) == ("count", True)
    vocab.rows = [_row("invoice", usage_notes=notes, code_refs=[f"{READ}:{r}" for r in LONG_REFS])]
    [served] = (await _try(prompt="an invoice")).matched
    assert served.line == p.line and served.tokens == p.tokens


async def test_a_preview_whose_line_fits_in_no_form_is_over_budget(
    stored: Ontology, vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 80)
    sent = [f"acme/billing:{r}" for r in LONG_REFS]
    p = (await _preview(usage_notes="x" * 300, code_refs=sent)).preview
    assert (p.delivered, p.why, p.code) == (False, "over_budget", "full")
    assert "Code: acme/billing:server/billing/models/invoice0.py#InvoiceRecord" in p.line
    vocab.rows = [
        _row("invoice", usage_notes="x" * 300, code_refs=[f"{READ}:{r}" for r in LONG_REFS])
    ]
    tried = await _try(prompt="an invoice")
    assert [(s.id, s.reason) for s in tried.skipped] == [("entity_type/invoice", "over_budget")]


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ({"usage_notes": "x", "status": "pending"}, "pending"),
        ({"usage_notes": "x", "status": "tombstoned"}, "retired"),
        ({"description": "A bill."}, "no_notes_or_refs"),
    ],
)
async def test_a_preview_says_why_agents_would_not_be_told(
    stored: Ontology, entry: dict[str, Any], why: str
) -> None:
    p = (await _preview(**entry)).preview
    assert (p.delivered, p.why) == (False, why)


async def test_a_preview_with_delivery_off_or_past_the_cap_is_not_delivered(
    stored: Ontology, vocab: Vocabulary, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vocabulary_entries_max", 2)
    # no build held: the cap is not checked
    assert (await _preview(name="zebra", usage_notes="x")).preview.delivered is True
    await _try(prompt="warm the cache")
    assert voc.cached("acme", "eng").last_id == "entity_type/invoice"
    p = (await _preview(name="zebra", usage_notes="x")).preview
    assert (p.delivered, p.why) == (False, "over_cap")
    assert (await _preview(name="account", usage_notes="x")).preview.delivered is True
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 0)
    off = await _preview(usage_notes="x")
    assert (off.enabled, off.preview.delivered, off.preview.why) == (False, False, "delivery_off")


async def test_a_preview_says_when_only_code_matches_the_term(stored: Ontology) -> None:
    alone = (await _preview(name="order", usage_notes="x")).preview
    assert alone.code_only is True
    named = (await _preview(name="order", usage_notes="x", aliases=["purchase order"])).preview
    assert named.code_only is False


async def test_a_preview_is_checked_as_a_register_and_sent_alone(stored: Ontology) -> None:
    with pytest.raises(ValidationError) as both:
        await _try(prompt="an invoice", entry={"kind": "entity_type", "name": "invoice"})
    assert both.value.extra["reason"] == "try_entry_with_prompt"
    assert both.value.message == (
        "Send entry alone: a preview of one term takes no prompt or file_path."
    )
    with pytest.raises(ValidationError) as misplaced:
        await _try(entry={"kind": "attribute", "name": "region", "aliases": ["area"]})
    assert misplaced.value.extra["reason"] == "aliases_on_attribute"
    await stored.ch.insert(
        "loom.namespace_ontology",
        [_stored("customer", kind="entity_type", usage_notes="x", aliases=["client"])],
    )
    with pytest.raises(ValidationError) as folded:
        await _preview(aliases=["clients"])
    assert folded.value.extra["reason"] == "alias_taken"
    assert stored.ch.inserted("namespace_ontology") == stored.final()


async def test_a_preview_of_a_relation_is_checked_with_the_aliases_it_would_serve(
    stored: Ontology,
) -> None:
    # `references` follows the seed, so a write of it serves `related_to`, sent or not; a
    # relation whose stored fields this build cannot read is refused, as a register that
    # does not send all seven relation fields is.
    await stored.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("RelatedTo", kind="entity_type"),
            _stored("rates", attributes='[{"name":"sev","type":"colour"}]'),
        ],
    )
    for name, reason in (("references", "alias_taken"), ("rates", "relation_unreadable")):
        with pytest.raises(ValidationError) as refused:
            await _preview(kind="relation_verb", name=name, description="Ours.")
        assert refused.value.extra["reason"] == reason
    assert refused.value.message == (
        "Not registered: the stored relation fields of rates are in a form this server "
        "cannot read; send all seven relation fields to replace them."
    )
    assert stored.ch.inserted("namespace_ontology") == stored.final()


async def test_a_preview_reads_the_relation_fields_a_save_sends(stored: Ontology) -> None:
    # `references` stores relation fields of its own and no alias, so serves none. A preview
    # that clears its last ones makes it follow the seed and serve `related_to`, as the save
    # would, and is refused before that save; keeping one is not.
    await stored.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("RelatedTo", kind="entity_type"),
            _stored("rates", attributes='[{"name":"sev","type":"colour"}]'),
            _stored("references", inverse="cites"),
        ],
    )
    references = {"kind": "relation_verb", "name": "references"}
    assert (await _preview(**references, from_types=[])).preview is not None
    for cleared in ({"inverse": ""}, SEED_DEFAULTS):
        with pytest.raises(ValidationError) as refused:
            await _preview(**references, **cleared)
        assert refused.value.extra == {
            "reason": "alias_taken",
            "field": "aliases[0]",
            "alias": "related_to",
            "other_kind": "entity_type",
            "other": "RelatedTo",
        }
    # Every relation field sent replaces the stored one, so all seven replace a row this
    # build cannot read, as in a register.
    sent = SEED_DEFAULTS | {"aliases": ["rate"]}
    tried = await _preview(kind="relation_verb", name="rates", **sent)
    assert tried.preview is not None
    # They apply to a relation only, as in a register.
    with pytest.raises(ValidationError) as misplaced:
        await _preview(inverse="billed_by")
    assert misplaced.value.extra["reason"] == "relation_fields_on_kind"
    assert stored.ch.inserted("namespace_ontology") == stored.final()


async def test_a_preview_line_names_the_parent_type_and_the_inverse_a_save_leaves(
    stored: Ontology,
) -> None:
    await stored.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("invoice", kind="entity_type", parent_type="document", usage_notes="Net."),
            _stored("billed_to", inverse="billed_by", aliases=["charged_to"]),
        ],
    )
    kept = await _preview(description="A bill.")
    assert kept.preview is not None and kept.preview.line == (
        "invoice (a kind of document) — A bill. Notes: Net."
    )
    moved = await _preview(parent_type="record")
    assert moved.preview is not None and moved.preview.line.startswith(
        "invoice (a kind of record). "
    )
    top = await _preview(parent_type="")
    assert top.preview is not None and top.preview.line == "invoice. Notes: Net."
    verb = await _preview(kind="relation_verb", name="billed_to", usage_notes="Who pays.")
    assert verb.preview is not None and verb.preview.line == (
        "billed_to (relation; inverse billed_by; also: charged_to). Notes: Who pays."
    )
    # A seed relation's row serves the seed's inverse.
    seed = await _preview(kind="relation_verb", name="caused_by", usage_notes="Root cause.")
    assert seed.preview is not None
    assert seed.preview.line.startswith("caused_by (relation; inverse causes) — ")
    with pytest.raises(ValidationError) as misplaced:
        await _preview(kind="relation_verb", name="billed_to", parent_type="")
    assert misplaced.value.extra["reason"] == "parent_on_kind"
    assert stored.ch.inserted("namespace_ontology") == stored.final()


@pytest.fixture
async def org_term(stored: Ontology, monkeypatch: pytest.MonkeyPatch) -> Ontology:
    """acme's org layer holds the accepted entity type `customer`, with notes and the
    alias `client`; eng, a memory namespace, sets nothing of it."""
    from server.identity.app import namespace_kinds

    async def kinds(_org: str, **_: Any) -> dict[str, str]:
        return {"eng": "memory"}

    monkeypatch.setattr(namespace_kinds, "kind_map", kinds)
    customer = _stored(
        "customer",
        namespace="_org",
        kind="entity_type",
        description="Someone who buys from us.",
        usage_notes="Say customer, not account.",
        aliases=["client"],
    )
    await stored.ch.insert("loom.namespace_ontology", [customer])
    return stored


async def test_an_org_terms_preview_says_whether_saving_it_follows_or_copies(
    org_term: Ontology,
) -> None:
    """Fails when the line of an org term a namespace follows loses the org's fields, or
    when the preview says a save that changes a shared field keeps following the org."""
    added = await _preview(name="customer", aliases=["client", "buyer"])
    assert added.layer_effect == "follows" and added.preview is not None
    assert added.preview.line.startswith("customer — Someone who buys from us. Notes: Say ")
    notes = await _preview(name="customer", usage_notes="Our own notes.")
    assert notes.layer_effect == "copies"
    dropped = await _preview(name="customer", aliases=[])
    assert dropped.layer_effect == "copies"
    assert org_term.ch.inserted("namespace_ontology") == org_term.final()  # nothing written


async def test_a_preview_of_a_seed_relation_the_org_hides_names_no_namespace_action(
    org_term: Ontology,
) -> None:
    """Fails when a preview that sends back the hidden status the list serves for the org's
    hide is told to hide the relation in the namespace, which the namespace cannot."""
    hidden = _stored("blocks", namespace="_org", status="tombstoned_unused")
    await org_term.ch.insert("loom.namespace_ontology", [hidden])
    blocks = {"kind": "relation_verb", "name": "blocks", "description": "Ours."}
    with pytest.raises(ValidationError) as refused:
        await _preview(**blocks, status="tombstoned")
    assert refused.value.message == (
        "Not registered: blocks is hidden at org acme, and a register does not change its "
        "status: leave status out to save eng's fields. An org admin shows it with "
        "org.set_inherited_ontology."
    )
    assert (await _preview(**blocks)).preview is not None


async def test_a_preview_keeps_a_shown_copy_of_a_seed_relation_the_org_hides(
    org_term: Ontology,
) -> None:
    """Fails when a preview that sends the seed's relation fields back over eng's copy of a
    seed relation the org hides says the save follows the seed, which the register refuses
    since the relation would then apply nowhere here, or when one that keeps a field of the
    copy's, or sends them over a copy hidden here, is refused."""
    await org_term.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("blocks", inverse="unblocked_by", from_types=["item"], to_types=["item"]),
            _stored("caused_by", status="tombstoned", inverse="led_to"),
            *(
                _stored(n, namespace="_org", status="tombstoned_unused")
                for n in ("blocks", "caused_by")
            ),
        ],
    )
    stored = len(org_term.ch.inserted("namespace_ontology"))
    blocks = {"kind": "relation_verb", "name": "blocks"}
    with pytest.raises(ValidationError) as refused:
        await _preview(**blocks, inverse="blocked_by")
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "not_inherited",
        "name",
    )
    assert refused.value.message.startswith(
        "Not registered: blocks is hidden at org acme, and eng's copy is the only way it "
        "applies here; "
    )
    assert (await _preview(**blocks, inverse="held_by")).layer_effect == "copies"
    hidden = await _preview(kind="relation_verb", name="caused_by", inverse="causes")
    assert hidden.layer_effect == "follows"
    assert len(org_term.ch.inserted("namespace_ontology")) == stored  # nothing written


async def test_the_org_line_reads_the_org_layer_alone_for_its_admin(
    org_term: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the org line takes the namespace's own fields, refuses as a namespace
    register would rather than as the org's, or is served to a namespace admin."""
    from server.auth import authz
    from server.core.errors import AuthInsufficientError

    asked: list[tuple[Any, ...]] = []

    async def org_admin(_auth: Any, role: Any, *, org: str, namespace: None) -> None:
        asked.append((role.name, org, namespace))

    monkeypatch.setattr(authz, "check_authorized", org_admin)
    # eng's own client would block a namespace's alias, never the org's
    await org_term.ch.insert(
        "loom.namespace_ontology", [_stored("client", kind="attribute", usage_notes="x")]
    )
    out = await _preview(name="customer", layer="org", usage_notes="Buyers.")
    assert out.preview is not None and out.preview.line == (
        "customer — Someone who buys from us. Notes: Buyers."
    )
    assert asked == [("ORG_ADMIN", "acme", None)]
    with pytest.raises(ValidationError) as refs:
        await _preview(name="customer", layer="org", code_refs=["acme/billing:a.py#A"])
    assert refs.value.extra["reason"] == "org_field_not_allowed"

    # the real check raises a bare PermissionError, which past the gate must answer 403
    async def namespace_admin(*_: Any, **__: Any) -> None:
        raise PermissionError("role ORG_ADMIN required")

    monkeypatch.setattr(authz, "check_authorized", namespace_admin)
    with pytest.raises(AuthInsufficientError) as refused:
        await _preview(name="customer", layer="org")
    assert refused.value.status_code == 403

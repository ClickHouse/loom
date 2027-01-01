"""What the ops a writer calls serve of a classed field to a caller whose access does not
include the class: a correction's passages, a metadata update's echo, a draft decision and
a dataset approval read `masked` where the item holds a value, and whole where the masking
(the item values, a mirror's owner or the caller's grants) cannot be read, as the write is
stored, while a read so served refuses; a source profile's preview, which masks nothing,
is refused."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import field_access
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.field_classes import EVERY, MASKED, Declaration, Held
from server.knowledge.api.models_anchors import DraftOut
from server.knowledge.api.models_citations import CitationAnswer, CitationRef
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput, KnowledgeDraftDecideOutput
from server.knowledge.api.models_knowledge import (
    DatasetOut,
    KnowledgeDatasetApproveInput,
    KnowledgeDatasetApproveOutput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpdateMetadataOutput,
)
from server.knowledge.app import (
    citation_passage,
    citations,
    client_channel,
    corrections,
    datasets,
    document_rules,
    drafts,
    field_masking,
    report_refs,
    source_profile,
    sources,
    writes,
)
from server.knowledge.app import correction_plan as plans
from server.knowledge.domain.citations import compared_text
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import document_drafts, mirrors
from server.knowledge.store import field_classes as store
from server.memory.app import provenance
from server.observability import degradations
from tests.unit._field_class_world import ClassedWorld, classed_world

ORG = "acme"
VALUE = "ACME-1234"
SHA = "a" * 64
QUOTE = "the plan is the annual one"
# Letters of a script that writes vowel signs, in alphabet order: three consonants, a
# vowel sign and three more consonants are one word as written.
_L1, _SIGN, _L2 = "\u0915\u0916\u0917", "\u093e", "\u091a\u091b\u091c"
# The stored words of a passage that is its own: its compared form is the stored text.
_OWN: Any = object()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    declared = Declaration("support", "customer", "customer_id", "facet:tickets/customer")
    return classed_world(monkeypatch, [declared])


async def _values_unread(*_: Any, **__: Any) -> Any:
    raise ConnectionError("down")


def _unread_noted() -> bool:
    return any("field_classes_unread" in note for note in degradations.current())


def _passage(
    uri: str, text: str, spans: list[list[int]], *, source: str | None = _OWN
) -> citation_passage.Passage:
    """A found quote's passage `text` of the document at `uri`, cut from the stored words
    `source`: its own text unless given, None for words that are not known."""
    answer = CitationAnswer(verdict="found", recheck=f"0:32:{'b' * 64}", text_sha256=SHA)
    answer._stored_at = ("support", uri)
    answer._passage_source = text if source is _OWN else source
    return citation_passage.Passage(answer, text, spans)


def _document(text: str) -> str:
    return f"Opening words. The renewal call with {text}: {QUOTE}. Closing words."


def _checked(uri: str, content: str) -> citation_passage.Passage:
    """The passage around QUOTE as the quote check cuts it from `content`, the text of the
    document at `uri`, with the stored words the check keeps for it."""
    pending = citations._Pending(0, CitationRef(key=uri, version=3), QUOTE, "")
    (answer,) = citations._verdicts([pending], content, 3, passages=True).values()
    assert answer.verdict == "found"
    answer._stored_at = ("support", uri)
    return citation_passage.Passage(answer, answer._passage, answer._quote_spans)


def _cited(uri: str) -> dict[str, Any]:
    reference = {"kind": "document", "namespace": "support", "key": uri, "version": 3}
    return {**reference, "sha256": SHA, "doc_sha256": SHA, "recheck": [f"0:32:{'b' * 64}"]}


def _item(name: str, uri: str) -> dict[str, Any]:
    target = {"memory_id": "11111111-1111-4111-8111-111111111111", "version": 7}
    target |= {"content_sha256": SHA, "memory_key": "", "memory_type": "semantic"}
    target |= {"agent": "-", "user_id": "-", "session_id": "-"}
    return {
        "item": name,
        "action": "revise",
        "target": target,
        "value": "Checkout is fixed.",
        "citations": [{**_cited(uri), "missed": 0}],
        "conflicting": [],
        "supports": [],
        "resolves": [],
    }


def test_a_corrections_passage_is_masked_with_its_quote_moved(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a writer reads a value of a class it lacks in the passage around a
    citation's quote, when the quote's span does not move with the masked text, or when a
    passage of an item that holds no value is changed."""
    world.value("t/1", VALUE)

    async def existing(*_: Any) -> tuple[None, None]:
        return None, None

    monkeypatch.setattr(plans, "_existing", existing)
    text = f"Checkout fails for {VALUE} since Monday"
    checks = [
        [_passage("t/1", text, [[0, 28]])],
        [_passage("t/2", text, [[0, 28]])],
    ]
    row = {"org": ORG, "namespace": "support"}
    classed, plain = asyncio.run(
        plans.served(row, [_item("a", "t/1"), _item("b", "t/2")], {}, checks, written=True)
    )
    ((cited,), (kept,)) = classed["citations"], plain["citations"]
    assert cited["passage"] == f"Checkout fails for {MASKED} since Monday"
    assert cited["quote_spans"] == [[0, 25]]
    assert (kept["passage"], kept["quote_spans"]) == (text, [[0, 28]])
    assert world.counted == [("customer_id", "corrections", 1)]


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param("ACME\u00a0Corp", id="no-break space"),
        pytest.param("ACME  Corp", id="run of spaces"),
        pytest.param("ACME\tCorp", id="tab"),
        pytest.param("\uff21\uff23\uff2d\uff25 Corp", id="full-width letters"),
        pytest.param("Su\ufb03x Corp", id="ligature"),
        pytest.param("Socie\u0301te\u0301 Corp", id="decomposed accent"),
    ],
)
async def test_a_corrections_passage_masks_a_value_in_the_form_quotes_are_compared_in(
    world: ClassedWorld, stored: str
) -> None:
    """The passage around a quote is cut from the compared form of its document. Fails
    when a mask does not find there the compared form of a value of a class the writer
    lacks, whole or as the part of it a cut passage begins or ends with, when the quote's
    span does not select the quote in the masked passage, when the passage is not
    counted once, or when a passage that reads as its stored words do once masked and
    compared reads `masked` whole."""
    world.value("t/1", stored)
    form = compared_text(stored)
    check = _checked("t/1", _document(stored))
    around = check.passage
    assert form in around and form != stored

    async def served(cut: citation_passage.Passage) -> tuple[str, str]:
        """The masked passage and what its quote span selects in it."""
        ((shown,),) = await citation_passage.masked(ORG, [[cut]], written=False)
        ((low, high),) = shown.quote_spans
        return shown.passage, shown.passage[low:high]

    assert await served(check) == (around.replace(form, MASKED), QUOTE)
    assert world.counted == [("customer_id", "corrections", 1)]
    # A passage cut inside the compared form, at its start and at its end.
    begins, ends = f"{form[2:]}: {QUOTE}.", f"{QUOTE} for {form[:-2]}"
    at = len(form[2:]) + 2
    assert await served(_passage("t/1", begins, [[at, at + len(QUOTE)]])) == (
        f"{MASKED}: {QUOTE}.",
        QUOTE,
    )
    assert await served(_passage("t/1", ends, [[0, len(QUOTE)]])) == (
        f"{QUOTE} for {MASKED}",
        QUOTE,
    )
    assert world.counted == [("customer_id", "corrections", 1)] * 3


@pytest.mark.parametrize(
    ("value", "text"),
    [
        pytest.param("ACME Corp", "\u2116ACME Corp", id="sign before a name"),
        pytest.param("4471", "contract \u21164471", id="sign before a number"),
        pytest.param("ACME-70", "ACME-70\u338f", id="sign after"),
        pytest.param("ACME Corp", "ACME Corp\u0301", id="mark after"),
        pytest.param("Socie", "Socie\u0301te\u0301 Corp", id="value that ends before a mark"),
        pytest.param("ACME Core\u0301", "ACME Core\u0301\u0323", id="second mark after"),
    ],
)
async def test_a_corrections_passage_reads_the_word_edges_of_the_stored_words_it_was_cut_from(
    world: ClassedWorld, value: str, text: str
) -> None:
    """The compared form folds a sign that is no word character to letters or digits and
    composes a mark into the letter before it, so a value that stands on whole words in
    the stored text has a word character beside it in the passage. Fails when such a
    passage does not read `masked` whole with its quote's span the mask, when it is not
    counted once under the value's class, or when a request that reads the class is
    served a changed passage or reads the item's values."""
    world.value("t/1", value)
    check = _checked("t/1", _document(text))
    assert check.answer._passage_source not in (None, check.passage)

    ((shown,),) = await citation_passage.masked(ORG, [[check]], written=False)

    assert (shown.passage, shown.quote_spans) == (MASKED, [[0, len(MASKED)]])
    assert world.counted == [("customer_id", "corrections", 1)]
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    world.reads.clear()
    ((shown,),) = await citation_passage.masked(ORG, [[check]], written=False)
    assert (shown, world.reads) == (check, [])


async def test_a_corrections_passage_reads_a_word_with_the_marks_written_in_it(
    world: ClassedWorld,
) -> None:
    """Fails when the passage around a quote does not read `masked` in place of the whole
    word a value is written in beside a combining mark, when the quote's span does not
    select the quote, or when the passage is not counted once."""
    world.value("t/1", _L1)
    word = f"{_L1}{_SIGN}{_L2}"
    check = _checked("t/1", _document(word))
    assert word in check.passage

    ((shown,),) = await citation_passage.masked(ORG, [[check]], written=False)

    ((low, high),) = shown.quote_spans
    assert (shown.passage, shown.passage[low:high]) == (check.passage.replace(word, MASKED), QUOTE)
    assert world.counted == [("customer_id", "corrections", 1)]


@pytest.mark.parametrize(
    "before",
    [
        pytest.param("", id="its own stored words"),
        pytest.param("\uff21 and ", id="other stored words"),
    ],
)
async def test_a_corrections_passage_reads_a_word_with_a_soft_hyphen_written_in_it(
    world: ClassedWorld, before: str
) -> None:
    """Fails when the passage around a quote does not read `masked` in place of the whole
    word a value is written in before a soft hyphen, in a passage that is its own stored
    words and in one that is not, when the quote's span does not select the quote, or
    when the passage is not counted once."""
    world.value("t/1", "ACME Corp")
    word = "ACME Corp\u00adoration"
    check = _checked("t/1", _document(f"{before}{word}"))
    assert word in check.passage
    assert check.answer._passage_source is not None
    assert (check.answer._passage_source == check.passage) == (not before)

    ((shown,),) = await citation_passage.masked(ORG, [[check]], written=False)

    ((low, high),) = shown.quote_spans
    assert (shown.passage, shown.passage[low:high]) == (check.passage.replace(word, MASKED), QUOTE)
    assert world.counted == [("customer_id", "corrections", 1)]


async def test_a_corrections_passage_reads_a_word_as_written_in_the_stored_words_it_was_cut_from(
    world: ClassedWorld,
) -> None:
    """A range is widened over the word as written in a passage and in the stored words
    it was cut from. Fails when a passage that is not its own stored words, with a
    combining mark after a value, does not read `masked` in place of the value and its
    mark, when its quote's span does not select the quote, or when it is not counted
    once; or when a passage that writes letters after such a mark or a soft hyphen,
    where its stored words end the word with a sign the compared form spells as those
    letters, does not read `masked` whole, counted once under the value's class."""
    world.value("t/1", "ACME Corp")
    marked = "ACME Corp\u0323"
    # A full-width letter outside the word: the passage is not its own stored words.
    check = _checked("t/1", _document(f"\uff21 and {marked}"))
    assert check.answer._passage_source not in (None, check.passage)
    assert f"A and {marked}:" in check.passage

    ((shown,),) = await citation_passage.masked(ORG, [[check]], written=False)

    ((low, high),) = shown.quote_spans
    assert (shown.passage, shown.passage[low:high]) == (
        check.passage.replace(marked, MASKED),
        QUOTE,
    )
    assert world.counted == [("customer_id", "corrections", 1)]
    # Stored words that end the word with a sign, and the passage cut from them.
    words, text = "about ACME Corp\u0302\u338f now", "about ACME Corp\u0302kg now"
    assert compared_text(words) == text
    cut = _passage("t/1", text, [[0, 5]], source=words)

    ((shown,),) = await citation_passage.masked(ORG, [[cut]], written=False)

    assert (shown.passage, shown.quote_spans) == (MASKED, [[0, len(MASKED)]])
    assert world.counted == [("customer_id", "corrections", 1)] * 2
    # Stored words that end the word with such a sign after a soft hyphen.
    words, text = "about ACME Corp\u00ad\u338f now", "about ACME Corp\u00adkg now"
    assert compared_text(words) == text
    cut = _passage("t/1", text, [[0, 5]], source=words)

    ((shown,),) = await citation_passage.masked(ORG, [[cut]], written=False)

    assert (shown.passage, shown.quote_spans) == (MASKED, [[0, len(MASKED)]])
    assert world.counted == [("customer_id", "corrections", 1)] * 3


async def test_a_corrections_passage_whose_stored_words_are_not_known_reads_masked_whole(
    world: ClassedWorld,
) -> None:
    """Fails when a passage whose stored words the check could not keep is served as cut
    where its document holds a value of a class the writer lacks, or reads `masked` where
    its document holds none. Fails also when a text that holds the value, beside a cut
    that selects none of it, runs past it or starts before it, and names stored words,
    does not read `masked` whole."""
    world.value("t/1", VALUE)
    text = "Checkout fails since Monday"
    checks = [
        [_passage("t/1", text, [[0, 14]], source=None)],
        [_passage("t/2", text, [[0, 14]], source=None)],
    ]

    ((classed,), (plain,)) = await citation_passage.masked(ORG, checks, written=False)

    assert (classed.passage, classed.quote_spans) == (MASKED, [[0, len(MASKED)]])
    assert (plain.passage, plain.quote_spans) == (text, [[0, 14]])
    assert world.counted == [("customer_id", "corrections", 1)]
    held = f"Checkout fails for {VALUE} since Monday"
    cuts = [(9, 9, held), (0, len(held) + 1, held), (-1, len(held), held)]
    for n, cut in enumerate(cuts, start=2):
        (outside,) = await field_masking.masked_texts(
            ORG, [(("support", "t/1"), held)], "corrections", cut_from=[[cut]]
        )
        assert (outside.text, outside.cuts) == (MASKED, ((0, len(held)),))
        assert world.counted == [("customer_id", "corrections", 1)] * n


@pytest.mark.parametrize(
    ("unread", "served"),
    [
        (False, (f"Ticket for {MASKED}", f"Opened by {MASKED}", [f"customer:{MASKED}", "billing"])),
        (True, (MASKED, MASKED, [MASKED, MASKED])),
    ],
    ids=["read", "unread"],
)
async def test_a_metadata_updates_echo_is_masked_under_its_document(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, unread: bool, served: tuple[Any, ...]
) -> None:
    """Fails when the echo of a stored update serves a value of a class the caller lacks,
    or, where the item's values cannot be read, refuses or serves a text unmasked."""
    world.value("t/1", VALUE)
    if unread:
        monkeypatch.setattr(store, "item_values", _values_unread)

    async def updated(_: Any) -> KnowledgeUpdateMetadataOutput:
        return KnowledgeUpdateMetadataOutput(
            updated=True,
            title=f"Ticket for {VALUE}",
            description=f"Opened by {VALUE}",
            tags=[f"customer:{VALUE}", "billing"],
        )

    monkeypatch.setattr(writes, "_update_metadata", updated)
    out = await writes.handle_knowledge_update_metadata(
        KnowledgeUpdateMetadataInput(org=ORG, namespace="support", source_uri="t/1", tags=[])
    )
    assert (out.title, out.description, out.tags) == served
    assert _unread_noted() is unread


def _decided() -> DraftOut:
    at = datetime(2030, 1, 2, tzinfo=UTC)
    return DraftOut(
        draft_id="d" * 36,
        namespace="support",
        source_uri="t/1",
        title=f"Refund for {VALUE}",
        author="agent:writer",
        author_kind="agent",
        session_id="-",
        base_revision=1,
        content_sha256="1" * 64,
        state="rejected",
        note=f"{VALUE} is not ours",
        created_at=at,
        updated_at=at,
    )


async def test_a_draft_decision_is_masked_and_unhashed_under_its_item(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the decided draft's title or note serves a value of a class the person
    lacks, or its hash, which a fetch of the draft drops, is served."""
    world.value("t/1", VALUE)
    draft = _decided()

    async def found(*_: Any, **__: Any) -> Any:
        return SimpleNamespace()

    async def rejected(*_: Any) -> KnowledgeDraftDecideOutput:
        return KnowledgeDraftDecideOutput(outcome="rejected", revision=1, draft=draft)

    monkeypatch.setattr(provenance, "deciding_actor", lambda: "human:dana")
    monkeypatch.setattr(document_rules, "require_person", lambda *_, **__: None)
    monkeypatch.setattr(client_channel, "resolve", lambda *_, **__: "http")
    monkeypatch.setattr(document_drafts, "get", found)
    monkeypatch.setattr(drafts, "_reject", rejected)
    out = await drafts.handle_knowledge_draft_decide(
        KnowledgeDraftDecideInput(
            org=ORG,
            namespace="support",
            source_uri="t/1",
            draft_id="d" * 36,
            decision="reject",
            note="not ours",
        )
    )
    assert (out.draft.title, out.draft.note) == (f"Refund for {MASKED}", f"{MASKED} is not ours")
    assert out.draft.content_sha256 == ""
    assert draft.title == f"Refund for {VALUE}"  # copied, never changed in place
    assert world.counted == [("customer_id", "draft", 2)]


async def test_a_stored_writes_answer_reads_masked_whole_where_its_masking_cannot_be_read(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write that is stored answers 503 `field_classes_unavailable`, which
    says to resend it, or serves a text unmasked, because the values its item holds could
    not be read; or when a read so served is not refused."""
    monkeypatch.setattr(store, "item_values", _values_unread)
    echo = KnowledgeUpdateMetadataOutput(
        updated=True, title=f"Ticket for {VALUE}", description="Opened", tags=["billing"]
    )
    await field_masking.mask_written(ORG, [(("support", "t/1"), echo)], "metadata")
    assert (echo.title, echo.description, echo.tags) == (MASKED, MASKED, [MASKED])
    decided = KnowledgeDraftDecideOutput(outcome="rejected", revision=1, draft=_decided())
    await field_masking.mask_decision(ORG, decided)
    assert (decided.draft.title, decided.draft.note) == (MASKED, MASKED)
    assert decided.draft.content_sha256 == ""
    assert _unread_noted()
    assert world.counted == []  # what the masking hides is not known
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking.mask_answers(ORG, [(("support", "t/1"), echo)], "metadata")


async def test_a_corrections_passage_reads_masked_whole_where_its_masking_cannot_be_read(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an op that may have stored a correction refuses for its passages'
    masking, or serves a passage unmasked; or when `knowledge.corrections.get` does not
    refuse."""
    monkeypatch.setattr(store, "item_values", _values_unread)
    checks = [[_passage("t/1", f"Checkout fails for {VALUE} since Monday", [[0, 28]])]]
    ((served,),) = await citation_passage.masked(ORG, checks, written=True)
    assert (served.passage, served.quote_spans) == (MASKED, [[0, len(MASKED)]])
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await citation_passage.masked(ORG, checks, written=False)


async def test_a_correction_get_refuses_and_a_write_serves_its_passage_masked_whole(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.corrections.get` serves a passage whose masking could not be
    read, or an op that may have stored the correction refuses for it."""
    monkeypatch.setattr(store, "item_values", _values_unread)
    at = datetime(2030, 1, 2, tzinfo=UTC).replace(tzinfo=None)
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": "support",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "correction_id": "cor-1",
        "version": 2,
        "attempt": 1,
        "opened_by": "human:dana",
        "run_id": "",
        "inputs": "[]",
        "limits": json.dumps({"max_stages": 20, "max_refs": 50, "max_usd": 2.5}),
        "max_idle_s": 3600,
        "state": "open",
        "result": "",
        "reason": "",
        "stages": "[]",
        "cost_usd": 0.0,
        "plan": json.dumps([_item("a", "t/1")]),
        "plan_sha256": SHA,
        "plan_state": "proposed",
        "plan_items": 1,
        "applied_items": 0,
        "outcomes": "[]",
        "decided_by": "",
        "decision_reason": "",
        "opened_at": at,
        "updated_at": at,
    }

    async def latest(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(row)

    async def passages(*_: Any) -> list[citation_passage.Passage]:
        return [_passage("t/1", f"Checkout fails for {VALUE} since Monday", [[0, 28]])]

    async def revisions(*_: Any, **__: Any) -> dict[str, int | None]:
        return {}

    async def acceptable(*_: Any) -> str:
        return ""

    async def existing(*_: Any) -> tuple[None, None]:
        return None, None

    monkeypatch.setattr(corrections_store, "latest", latest)
    monkeypatch.setattr(citation_passage, "passages", passages)
    monkeypatch.setattr(report_refs, "revisions_now", revisions)
    monkeypatch.setattr(corrections, "accept_refusal", acceptable)
    monkeypatch.setattr(plans, "_existing", existing)
    admin = corrections.Caller(opener="human:dana", person="dana", admin=True)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await corrections.read_correction(ORG, "support", "cor-1", admin)
    served = await corrections.served_to(row, admin, written=True)
    ((cited,),) = [item.citations for item in served.plan]
    assert (cited.passage, cited.quote_spans) == (MASKED, [[0, len(MASKED)]])
    assert _unread_noted()


async def _grants_unread(*_: Any) -> Any:
    raise BackendUnavailableError("grants could not be read; retry shortly")


async def _owners_unread(*_: Any, **__: Any) -> Any:
    raise ConnectionError("down")


@pytest.mark.parametrize(
    ("namespace", "unread"),
    [
        ("support", (field_access, "held", _grants_unread)),
        ("acl-89abcdef0123456789abcdef", (mirrors, "owners_of", _owners_unread)),
    ],
    ids=["grant", "mirror_owner"],
)
async def test_an_unread_grant_or_mirror_owner_refuses_a_read_and_masks_a_stored_write_whole(
    world: ClassedWorld,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    unread: tuple[Any, str, Any],
) -> None:
    """Fails when a grant or a mirror's owner that cannot be read fails the answer of a
    stored write with a 503 that says to resend it, or serves a text unmasked; or when a
    read so served answers anything but 503 `field_classes_unavailable`."""
    monkeypatch.setattr(*unread)
    stored = (namespace, "t/1")
    echo = KnowledgeUpdateMetadataOutput(
        updated=True, title=f"Ticket for {VALUE}", description="Opened", tags=["billing"]
    )
    with pytest.raises(field_masking.FieldClassesUnavailable) as refused:
        await field_masking.mask_answers(ORG, [(stored, echo)], "metadata")
    assert refused.value.extra["retry_after_s"] == 5
    await field_masking.mask_written(ORG, [(stored, echo)], "metadata")
    assert (echo.title, echo.description, echo.tags) == (MASKED, MASKED, [MASKED])
    assert _unread_noted()


@pytest.mark.parametrize(
    ("unread", "sheet"), [(False, f"{MASKED} orders"), (True, MASKED)], ids=["read", "unread"]
)
async def test_a_dataset_approval_is_masked_as_its_read_is(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, unread: bool, sheet: str
) -> None:
    """Fails when a stored approval serves a value of a class the caller lacks, or, where
    the item's values cannot be read, refuses or serves a text unmasked."""
    world.value("t/1", VALUE)
    if unread:
        monkeypatch.setattr(store, "item_values", _values_unread)
    dataset = DatasetOut(
        dataset_id="d1",
        source_uri="t/1",
        name="orders",
        sheet=f"{VALUE} orders",
        revision=1,
        snapshot_id="s1",
        schema_state="approved",
        columns=[],
        row_count=2,
    )

    async def approved(_: Any) -> KnowledgeDatasetApproveOutput:
        return KnowledgeDatasetApproveOutput(found=True, dataset=dataset)

    monkeypatch.setattr(datasets, "_approve", approved)
    out = await datasets.handle_knowledge_dataset_approve(
        KnowledgeDatasetApproveInput.model_construct(org=ORG, namespace="support", source_uri="t/1")
    )
    assert out.dataset is not None and out.dataset.sheet == sheet
    assert _unread_noted() is unread


async def test_a_profile_preview_is_refused_where_a_class_is_hidden(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a preview, which quotes its items' text and facet values unmasked, is
    served to a writer whose access lacks a class the namespace declares, or refused to
    one whose access includes it."""
    previewed: list[Any] = []

    async def preview(src: Any, sent: Any) -> Any:
        previewed.append(src)
        raise LookupError("the preview ran")

    monkeypatch.setattr(sources, "records_receipts", lambda: lambda handler: handler)
    monkeypatch.setattr(source_profile, "preview", preview)
    src = SimpleNamespace(
        org=ORG, namespace="support", name="tickets", kind="web", credential_mode="shared"
    )
    src.worker_history = None
    dry_run = SimpleNamespace(dry_run=True)
    with pytest.raises(AuthInsufficientError) as refused:
        await sources._set_profile(src, dry_run, None)  # type: ignore[arg-type]
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "customer_id" in refused.value.message and previewed == []
    world.held["support"] = EVERY
    with pytest.raises(LookupError):
        await sources._set_profile(src, dry_run, None)  # type: ignore[arg-type]
    assert previewed == [src]

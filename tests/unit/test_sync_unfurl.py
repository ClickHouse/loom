"""A sync turn's writes on a source with an unfurl option: `write_document` quotes the
pages an item's links point to from the turn's gate and counts them there, a page that
writes an erased person's form is left out and the item written without it, a value in a
quoted page is masked where the turn's policy refuses while one in the item's own text is
refused, an item screened before its fetch that quotes no page is screened once, what the
screen changes in a quoted page keeps the item's original, the turn records its counts in
the source's `sync.unfurl`, and a reconversion of a copy that quotes pages compares the
item's own text. Only the fetch is a fake; the store is `test_keep_out_content`'s."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import SecretRefusedError
from server.core.hashing import sha256_document_text, sha256_text
from server.knowledge.app import screening, source_gate, source_sync, suppression
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.domain import convert, hidden_text
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.source_controls import Controls
from server.knowledge.domain.unfurl import UnfurlConfig, append
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.settings import settings
from server.workers import pass_context
from tests.unit import test_keep_out_content as kept
from tests.unit.test_bulk_screening import CLOUD
from tests.unit.test_bulk_screening import reads as reads  # the fixture
from tests.unit.test_keep_out_content import sync as sync  # the fixture
from tests.unit.test_knowledge_writes import _source

AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
CFG = UnfurlConfig(hosts=frozenset({"docs.example.com"}), per_item=3, timeout_s=5, max_chars=999)
PAGE_URL = "https://docs.example.com/runbook"
# A link signed with a credential-shaped value, which the screen unsigns.
SIGNED_LINK = "https://files.example.com/zones.png?X-Store-Signature=test-Qm9Lp2Xr8Tz4Vw6Yb3Nc5Df7"
ITEM = f"Onboarding steps: {PAGE_URL} and https://other.example.com/x"


@pytest.fixture
def turn(sync: kept.Synced, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A gated turn of the source with `CFG` (its suppressor holding `kept._entry()`),
    every page answering `text`, and each upsert recorded with its arguments."""
    src = _source()
    state: dict[str, Any] = {
        "text": "Bring a laptop on day one.",
        "asked": [],
        "upserts": [],
        "gate": source_gate.Gate(
            src,
            Controls(src.source_id),
            HeldSet({}, {}),
            AT,
            kept_before={},
            known={},
            suppressor=suppression.Suppressor.of(src.org, [kept._entry()]),
            unfurl=CFG,
        ),
    }

    async def fetch(url: str, _cfg: UnfurlConfig, _timeout: float) -> unfurl_app.FetchOutcome:
        state["asked"].append(url)
        return unfurl_app.Page(AT, state["text"].encode(), "text", "utf-8")

    async def upsert(request: Any, **kw: Any) -> None:
        state["upserts"].append((request, kw))

    async def no_rule(*_: Any, **__: Any) -> str:
        return ""

    monkeypatch.setattr(unfurl_app, "_fetch", fetch)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(source_gate, "recheck", no_rule)
    monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
    return state


async def _write(
    state: dict[str, Any],
    content: str,
    uri: str = "gdrive://acme/f/other",
    hidden: hidden_text.HiddenMarks | None = None,
    original: bytes = b"",
) -> bool:
    item = {
        "id": "f1",
        "name": "Onboarding",
        "modifiedTime": "2026-12-02T03:04:05Z",
        "mimeType": "application/pdf",
    }
    with pipeline_actor(source_sync.SYNC_WORKER_ACTOR), source_gate.bound(state["gate"]):
        return await source_sync.write_document(
            _source(),
            item,
            uri,
            content,
            ingested_format="markdown",
            hidden=hidden,
            original=original,
        )


async def test_a_sync_write_quotes_the_linked_page_and_counts_it_on_the_gate(
    turn: dict[str, Any],
) -> None:
    """Fails when the item's link to a listed host is not quoted after its text, when the
    upsert is not given the sections, when its description is the quoted text's, or when
    the turn's gate does not count the links by outcome."""
    assert await _write(turn, ITEM) is True
    ((request, kw),) = turn["upserts"]
    assert request.content.startswith(f"{ITEM}\n\n> Unfurled from {PAGE_URL} at ")
    assert "Unfurled" not in request.description
    sections = kw["unfurled"]
    assert [s.url for s in sections.sections] == [PAGE_URL]
    assert sections.item_text(request.content) == ITEM
    assert turn["asked"] == [PAGE_URL]
    assert turn["gate"].unfurl_counts == Counter({"fetched": 1, "not_allowlisted": 1})


async def test_a_link_in_a_passage_the_item_hides_is_never_requested(
    turn: dict[str, Any],
) -> None:
    hidden_link = "https://docs.example.com/hidden"
    content = f"Visible text. {hidden_link} is in a passage the file hid."
    start = content.index(hidden_link)
    span = hidden_text.HiddenSpan("sha", "display_none", "p", start, len(content))
    assert await _write(turn, content, hidden=hidden_text.HiddenMarks((span,), True)) is True
    ((request, kw),) = turn["upserts"]
    assert turn["asked"] == [] and request.content == content and kw["unfurled"] is None


async def test_a_link_only_in_a_hidden_passage_is_no_reason_to_screen_before_the_fetch(
    turn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item whose one link to a listed host is in a passage it hides is
    screened on its own under a refuse policy, though no page of it can be quoted."""
    screened: list[str] = []

    async def screen_text(**kw: Any) -> screening.Screened:
        screened.append(kw["content"])
        raise AssertionError("no screen before the write")

    monkeypatch.setattr(screening, "screen_text", screen_text)
    hidden_link = "https://docs.example.com/hidden"
    content = f"Visible text. {hidden_link} is in a passage the file hid."
    start = content.index(hidden_link)
    span = hidden_text.HiddenSpan("sha", "display_none", "p", start, len(content))
    with screening.sync_turn(screening.ScreenPolicy("refuse")):
        assert await _write(turn, content, hidden=hidden_text.HiddenMarks((span,), True))
    assert screened == [] and turn["asked"] == []


async def test_a_page_that_names_an_erased_person_is_left_out_and_the_item_written(
    turn: dict[str, Any], sync: kept.Synced
) -> None:
    """Fails when the keep-out reads the item's own text alone and quotes a page that
    writes a form of the person an erasure erased the document for, or when such a page
    keeps the item out and retires its copy: the item is written without the page, its
    link counted failed."""
    turn["text"] = "Questions go to ana@acme.com"
    assert await _write(turn, ITEM, uri=kept.URI) is True
    ((request, kw),) = turn["upserts"]
    assert request.content == ITEM and kw["screened"] is None
    sections = kw["unfurled"]
    assert (sections.sections, dict(sections.skipped)) == ((), {"failed": 1, "not_allowlisted": 1})
    assert turn["gate"].unfurl_counts == Counter({"failed": 1, "not_allowlisted": 1})
    assert sync.deletes == []


async def test_an_item_its_own_text_keeps_out_fetches_no_page(
    turn: dict[str, Any], sync: kept.Synced
) -> None:
    """Fails when the item's links are fetched before the keep-out reads its own text."""
    assert await _write(turn, f"{ITEM} Questions go to ana@acme.com", uri=kept.URI) is False
    assert turn["asked"] == [] and turn["upserts"] == [] and sync.deletes == [kept.URI]


async def test_a_quoted_secret_is_masked_and_the_items_own_is_refused_where_the_turn_refuses(
    turn: dict[str, Any], reads: list[list[str]]
) -> None:
    """Fails when a value in a quoted page refuses the item under a refuse policy, when
    the item's own text is then screened under a policy that masks, or when an item its
    own text refuses fetches a page first."""
    turn["text"] = f"Deploy with the key {CLOUD} from the vault."
    with screening.sync_turn(screening.ScreenPolicy("refuse")):
        assert await _write(turn, ITEM) is True
        ((request, kw),) = turn["upserts"]
        assert CLOUD not in request.content and kw["screened"].content == request.content
        with pytest.raises(SecretRefusedError):
            await _write(turn, f"{ITEM} Key {CLOUD}.")
    assert len(turn["upserts"]) == 1
    assert turn["asked"] == [PAGE_URL]  # the first write's alone


@pytest.mark.parametrize(
    "page",
    [
        f"Deploy with the key {CLOUD} from the vault.",
        f"The diagram: {SIGNED_LINK} shows the zones.",
    ],
    ids=["masked_value", "signed_link"],
)
async def test_what_the_screen_changes_in_a_quoted_page_keeps_the_items_original(
    turn: dict[str, Any], reads: list[list[str]], page: str
) -> None:
    """Fails when a value masked, or a link unsigned, in a page the item quotes drops the
    original of a file that never held it, or the one its stored copy carries: the
    original's bytes hold the item alone. A value masked in the item's own text still
    drops it."""
    turn["text"] = page
    assert await _write(turn, ITEM, original=b"%PDF-1.7 onboarding") is True
    ((request, kw),) = turn["upserts"]
    assert CLOUD not in request.content and "X-Store-Signature" not in request.content
    assert request.original_bytes_b64 and not kw["screened"].drop_original
    assert await _write(turn, f"{ITEM} Key {CLOUD}.", original=b"%PDF-1.7 onboarding") is True
    _, (request, kw) = turn["upserts"]
    assert request.original_bytes_b64 is None and kw["screened"].drop_original


async def test_an_item_that_quotes_nothing_screens_under_the_turns_policy(
    turn: dict[str, Any],
) -> None:
    refusing = screening.ScreenPolicy("refuse")
    with screening.sync_turn(refusing):
        assert await _write(turn, "No link here.") is True
    ((_, kw),) = turn["upserts"]
    assert kw["screen_policy"] is refusing and kw["screened"] is None and kw["unfurled"] is None


async def test_an_item_screened_before_its_fetch_that_quotes_no_page_is_screened_once(
    turn: dict[str, Any], reads: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item screened before its fetch under a refuse policy, whose link to a
    listed host then quotes no page, is screened again by its write: the screen before
    the fetch read the same title, text and description, and stands for the write's."""
    screen_text = screening.screen_text
    screened: list[str] = []

    async def counted(**kw: Any) -> screening.Screened:
        screened.append(kw["content"])
        return await screen_text(**kw)

    async def not_found(url: str, _cfg: UnfurlConfig, _timeout: float) -> unfurl_app.FetchOutcome:
        turn["asked"].append(url)
        return unfurl_app.Unusable("status")

    monkeypatch.setattr(screening, "screen_text", counted)
    monkeypatch.setattr(unfurl_app, "_fetch", not_found)
    with screening.sync_turn(screening.ScreenPolicy("refuse")):
        assert await _write(turn, ITEM) is True
    ((request, kw),) = turn["upserts"]
    assert (screened, turn["asked"]) == ([ITEM], [PAGE_URL])
    assert kw["screened"].content == request.content == ITEM
    assert kw["screened"].description == request.description == convert.description_of(ITEM)
    assert kw["unfurled"].sections == ()


async def test_a_write_with_unfurl_off_states_that_it_quotes_no_page(
    turn: dict[str, Any],
) -> None:
    """Fails when a sync write on a source whose unfurl is off leaves the sections out of
    the upsert: the write would then carry its copy's, and a page the item no longer
    quotes would stay a section of the text it now ends with."""
    turn["gate"].unfurl = None
    assert await _write(turn, ITEM) is True
    ((request, kw),) = turn["upserts"]
    assert request.content == ITEM and "unfurled" in kw and kw["unfurled"] is None
    assert turn["asked"] == []


async def test_a_stopped_pass_fetches_no_page(
    turn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that was stopped, or lost its lease, still fetches an item's
    pages before it refuses the write."""

    def stopped() -> None:
        raise pass_context.PassStopped

    monkeypatch.setattr(source_sync.pass_context, "check_stop", stopped)
    with pytest.raises(pass_context.PassStopped):
        await _write(turn, ITEM)
    assert (turn["asked"], turn["upserts"]) == ([], [])


async def test_the_turn_records_its_counts_in_the_sources_sync_state(
    turn: dict[str, Any],
) -> None:
    """Fails when the gate's counts do not reach the sync state, when a zero count is
    kept, or when a turn that counted no link leaves the last turn's counts."""
    gate = turn["gate"]
    gate.unfurl_counts.update({"fetched": 2, "failed": 0})
    result = source_sync.TurnResult()
    await source_sync._close_gate(gate, result)
    assert result.unfurl == {"fetched": 2}
    detail: dict[str, Any] = {}
    source_sync._record_turn(detail, result, "2026-12-13T13:00:00+00:00", transcribing=False)
    assert detail["unfurl"] == {"fetched": 2}
    source_sync._record_turn(
        detail, source_sync.TurnResult(), "2026-12-13T14:00:00+00:00", transcribing=False
    )
    assert "unfurl" not in detail


def test_a_reconversion_compares_the_item_text_of_a_copy_that_quotes_pages() -> None:
    """Fails when a reconverted file whose text is a quoting copy's own is not the
    copy's: the stored text's hash covers the quoted pages too."""
    content, f = "# Plan\n\nThe steps, in order.", {"name": "Plan"}
    item = sha256_document_text(f"Plan\n{content}")
    assert source_sync._same_text(f, content, sha256_text(content), "")
    assert source_sync._same_text(f, content, "hash-of-the-quoting-text", item)
    assert not source_sync._same_text(f, content + " Edited.", "hash-of-the-quoting-text", item)
    assert not source_sync._same_text(f, content, "hash-of-the-quoting-text", "")


async def test_a_flagged_copy_reads_the_item_hash_its_sections_record() -> None:
    """Fails when a copy's quoted sections give their item hash while they are bound to
    another row (a value an older build carried over new text)."""
    _, sections = append("item", [(PAGE_URL, AT, "page")], item_sha256="item-hash", skipped={})
    row = {
        "source_uri": "gdrive://acme/f/plan",
        "version": 1,
        "revision": 1,
        "inline_pictures": 1,
        "stored_content_sha256": "whole",
        "stored_unfurl_json": sections.json(row_sha256="row"),
        "row_sha256": "row",
    }
    (doc,) = await sources_store._with_liveness(None, [row], "", {}, "ignore")  # type: ignore[arg-type]
    assert doc["stored_item_sha256"] == "item-hash"
    (carried,) = await sources_store._with_liveness(  # type: ignore[arg-type]
        None, [{**row, "row_sha256": "edited"}], "", {}, "ignore"
    )
    assert carried["stored_item_sha256"] == ""

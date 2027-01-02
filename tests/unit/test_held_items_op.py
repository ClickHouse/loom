"""`knowledge.source.held`: the list shows the held values of the documents' live revisions,
a release stores its decision and puts the value back at each placeholder, a purge stores
its decision with no sealed value, masks, purges the versions below its rewrite and
deletes the versions of the value's row older than its decision. An
unconfirmed call describes the item and writes nothing; only a confirmed release or purge
writes an audit row, once its decision is stored, also when what follows it fails. A purge of a document a legal hold covers is refused, and no decision
is stored while a replica runs a build whose purge would delete it."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach
from server.core import ch
from server.core.cursor_envelope import pack
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    CursorFiltersChangedError,
    CursorInvalidError,
    HoldsUnreadableError,
    LegalHoldError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.core.field_classes import Declaration
from server.core.hashing import sha256_text
from server.knowledge.api.models_held import HELD_LIST_MAX, KnowledgeSourceHeldInput
from server.knowledge.api.ops_held import knowledge_source_held
from server.knowledge.app import held_items as app
from server.knowledge.app import screening, writes
from server.knowledge.domain import screen, unfurl
from server.knowledge.domain.source_controls import HELD_DECISIONS_MIGRATION
from server.knowledge.store import document_purge
from server.knowledge.store import held_items as store
from server.knowledge.store.pg_documents import HeadMoved
from server.observability import degradations
from server.operations.base import Role
from tests.unit._field_class_world import parties_world, requests_with_another_party
from tests.unit.embedder_tokens import set_windows
from tests.unit.held_items_world import PLACEHOLDER, URI, VALUE, World, head, row, source
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.test_knowledge_writes import _Store as _Documents

# The gate itself, before the fixture opens it.
REQUIRE_OPEN = screening.require_open
# The document write itself, before the fixture stands in for it.
REAL_UPSERT = writes.handle_knowledge_upsert
AT = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)
DOC_ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def call(**over: Any) -> Any:
    body = {"org": "acme", "namespace": "docs", "name": "wiki", **over}
    return app.handle_knowledge_source_held(KnowledgeSourceHeldInput(**body))


def test_the_op_is_a_namespace_admins_and_writes_its_own_audit_rows() -> None:
    assert knowledge_source_held.required_role == Role.ADMIN
    assert (knowledge_source_held.audit, knowledge_source_held.idempotent) == (False, False)


async def test_a_list_shows_only_the_items_of_each_documents_live_revision(world: World) -> None:
    old = row(2, uri="kb://acme/old.md", revision=1)
    world.pages = [[row(1), old]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}, old["source_uri"]: {"revision": 2}}
    out = await call()
    assert [(i.item_id, i.title, i.revision) for i in out.items] == [
        (row(1)["item_id"], "Runbook", 2)
    ]
    assert out.next_cursor == ""
    assert world.events("audit") == []


async def test_a_list_pages_after_its_last_item_and_refuses_another_sources_cursor(
    world: World,
) -> None:
    page = [row(n, uri=f"kb://acme/{n:03}.md") for n in range(1, HELD_LIST_MAX + 2)]
    world.pages = [page]
    world.labels = {r["source_uri"]: {"revision": 2, "title": ""} for r in page}
    out = await call()
    assert len(out.items) == HELD_LIST_MAX and out.next_cursor
    world.pages = [page[HELD_LIST_MAX:]]
    second = await call(cursor=out.next_cursor)
    last = page[HELD_LIST_MAX - 1]
    assert world.events("listed")[-1][1] == (last["source_uri"], last["match_hmac"])
    assert [i.item_id for i in second.items] == [page[-1]["item_id"]]
    world.src = source(name="other")
    with pytest.raises(CursorFiltersChangedError):
        await call(name="other", cursor=out.next_cursor)


def _stale_page(first: int) -> list[dict[str, Any]]:
    """A full page of rows of revisions older than their heads (`_labels`)."""
    return [
        row(n, uri=f"kb://acme/{n:04}.md", revision=1)
        for n in range(first, first + HELD_LIST_MAX + 1)
    ]


def _labels(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["source_uri"]: {"revision": 2} for r in rows}


async def test_a_list_reads_past_a_page_of_rows_it_leaves_out(world: World) -> None:
    stale = _stale_page(1)
    world.pages = [stale, [row(9000)]]
    world.labels = _labels([*stale, row(9000)])
    degradations.begin()
    out = await call()
    assert [i.item_id for i in out.items] == [row(9000)["item_id"]]
    assert out.next_cursor == ""
    assert degradations.current() == []


async def test_a_list_stops_after_its_pages_with_a_cursor_that_names_no_address(
    world: World,
) -> None:
    """Every row of five pages is left out: the answer lists none, says that it stopped
    at the rows one call reads in a note that names no row and no count, and its cursor
    reads on after the last row read without naming that row's address."""
    pages = [_stale_page(1 + i * (HELD_LIST_MAX + 1)) for i in range(5)]
    world.pages = [*pages, [row(9000)]]
    world.labels = _labels([r for page in pages for r in page] + [row(9000)])
    degradations.begin()
    out = await call()
    assert out.items == [] and out.next_cursor and len(world.events("listed")) == 5
    assert degradations.current() == ["knowledge.source.held: list_capped"]
    cursor = out.next_cursor
    assert b"kb://" not in base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    second = await call(cursor=out.next_cursor)
    last = pages[-1][-1]
    assert world.events("listed")[-1][1] == (last["source_uri"], last["match_hmac"])
    assert [i.item_id for i in second.items] == [row(9000)["item_id"]]


async def test_a_list_pages_past_an_item_of_a_long_address(world: World) -> None:
    long_uri = "kb://acme/" + "a" * 2038
    page = [row(n, uri=f"kb://acme/{n:03}.md") for n in range(1, HELD_LIST_MAX + 2)]
    page[HELD_LIST_MAX - 1] = row(HELD_LIST_MAX, uri=long_uri)
    world.pages = [page, []]
    world.labels = {r["source_uri"]: {"revision": 2, "title": ""} for r in page}
    out = await call()
    assert len(long_uri) == 2048 and out.items[-1].source_uri == long_uri
    await call(cursor=out.next_cursor)
    assert world.events("listed")[-1][1] == (long_uri, page[HELD_LIST_MAX - 1]["match_hmac"])


async def test_a_cursor_whose_position_was_not_sealed_here_is_refused(world: World) -> None:
    forged = pack({"at": "not-sealed"}, app._digest(world.src))
    with pytest.raises(CursorInvalidError):
        await call(cursor=forged)
    assert world.events("listed") == []


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_an_unconfirmed_call_describes_the_item_and_writes_nothing(
    world: World, action: str
) -> None:
    world.rows = {row(1)["item_id"]: row(1)}
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    with pytest.raises(ValidationError) as caught:
        await call(action=action, item_id=row(1)["item_id"])
    detail = caught.value.to_detail()
    assert detail["code"] == "CONFIRM_REQUIRED"
    assert {k: detail[k] for k in ("source", "document", "source_uri", "kind", "action")} == {
        "source": "wiki",
        "document": "Runbook",
        "source_uri": URI,
        "kind": "github_token",
        "action": action,
    }
    assert detail["held_at"].startswith("2026-11-02T10:00")
    assert VALUE not in str(detail)
    assert ("purge" in action) == ("deleted for good" in detail["message"])
    assert world.events("insert") == world.events("audit") == world.events("upsert") == []


@pytest.mark.parametrize("confirm", ["", "f" * 24])
async def test_an_unknown_item_is_not_found_with_or_without_confirm(
    world: World, confirm: str
) -> None:
    with pytest.raises(NotFoundError):
        await call(action="release", item_id="f" * 24, confirm=confirm)
    assert world.events("insert") == []


async def test_a_copy_a_read_withholds_is_not_listed_and_answers_as_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def served(org: str, ns: str, uris: list[str], **_: Any) -> list[str]:
        return [u for u in uris if u != URI]

    async def hidden(org: str, ns: str, uri: str, **_: Any) -> bool:
        return uri == URI

    monkeypatch.setattr(app.copy_freshness, "served", served)
    monkeypatch.setattr(app.copy_freshness, "hidden", hidden)
    world.pages = [[row(1)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    assert (await call()).items == []
    assert world.events("labels") == []
    world.rows = {row(1)["item_id"]: row(1)}
    with pytest.raises(NotFoundError):
        await call(action="purge", item_id=row(1)["item_id"], confirm=row(1)["item_id"])
    assert world.events("insert") == world.events("audit") == []


async def test_a_release_or_purge_needs_an_item_id(world: World) -> None:
    with pytest.raises(ValidationError) as caught:
        await call(action="purge")
    assert caught.value.to_detail()["reason"] == "item_id_missing"


async def test_a_release_stores_the_decision_then_restores_every_placeholder(world: World) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here, and {PLACEHOLDER} there")}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    kinds = [k for k, _ in world.log if k in ("insert", "upsert", "audit")]
    assert kinds == ["insert", "upsert", "audit"]
    (decision,) = world.events("insert")[0]
    # Who decided is the audit row's actor, never stored on the held row.
    assert (decision["state"], decision["decided_by"], decision["sealed_span"]) == (
        "released",
        "",
        "sealed",
    )
    assert "version" not in decision and world.events("holds") == []
    body, kwargs = world.events("upsert")[0]
    assert body.content == f"use {VALUE} here, and {VALUE} there"
    assert (kwargs["review_route"], kwargs["read_version"], kwargs["rewrite"]) == (
        "internal:held-release",
        50,
        True,
    )
    assert kwargs["stamp"]["actor"] == "process:held-values"
    assert (out.state, out.rewritten, out.revision) == ("released", True, 3)
    event, audited = world.events("audit")[0]
    assert event == "knowledge.source.held"
    assert audited["subject"] == {
        "source": "wiki",
        "action": "release",
        "item_id": held["item_id"],
        "state": "released",
        "revision": 3,
    }
    assert world.events("metric") == ["released"]


async def test_a_release_inside_a_quoted_page_keeps_every_page_quoted(world: World) -> None:
    """Fails when the rewrite leaves the quoted pages to the carry of an edit with no map,
    which drops the page the value is released in, and every page before it, so their
    text reads as the item's own."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    first, second = "https://docs.example.com/a", "https://docs.example.com/b"
    text, sections = unfurl.append(
        "The runbooks:",
        [(first, AT, f"Deploy with {PLACEHOLDER} today."), (second, AT, "Roll back by zone.")],
        item_sha256="item",
        skipped={},
    )
    stored = head(text).model_copy(update={"unfurl_json": sections.json(row_sha256="row")})
    world.heads = {URI: stored}
    await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    body, kwargs = world.events("upsert")[0]
    moved = kwargs["unfurled"]
    assert [body.content[s.start : s.end] for s in moved.sections] == [
        unfurl.quote_block(first, AT, f"Deploy with {VALUE} today."),
        unfurl.quote_block(second, AT, "Roll back by zone."),
    ]
    assert moved.item_sha256 == "item" and moved.content_sha256 == sha256_text(body.content)


async def test_a_releases_rewrite_screens_with_reads_that_see_its_decision(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rewrite's screen reads the decision the release just stored: under sequential
    reads, or a replica that has not caught up holds the value again."""
    seen: list[bool] = []

    async def decisions_for(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        seen.append(ch.sequential_reads_active())
        return {}

    async def upsert(body: Any, **kwargs: Any) -> Any:
        await writes.screened_body(body)
        return SimpleNamespace(written=True, revision=3)

    async def hold_key() -> bytes:
        return b"k" * 32

    async def screen_open() -> bool:
        return True

    monkeypatch.setattr(store, "decisions_for", decisions_for)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(screening, "hold_key", hold_key)
    monkeypatch.setattr(screening, "screen_open", screen_open)
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert (out.rewritten, seen) == (True, [True])


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_a_decision_whose_rewrite_fails_is_audited_and_a_repeat_finishes_it(
    world: World, action: str
) -> None:
    """The decision stands once stored, and the document's next write applies it: its
    audit row is written although the rewrite after it fails, and a repeat stores no new
    decision and rewrites the head."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.upsert_error = BackendUnavailableError("The embedder did not answer.")
    with pytest.raises(BackendUnavailableError):
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    ((decision,),) = world.events("insert")
    ((event, audited),) = world.events("audit")
    assert event == "knowledge.source.held" and audited["actor"] == "user:admin"
    subject = audited["subject"]
    assert (subject["action"], subject["state"], subject["revision"]) == (
        action,
        decision["state"],
        0,
    )
    assert world.events("purge") == world.events("drop") == []
    world.rows = {held["item_id"]: {**decision, "version": 101}}
    world.upsert_error = None
    out = await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    assert len(world.events("insert")) == 1 and len(world.events("upsert")) == 2
    assert (out.state, out.rewritten, out.revision) == (decision["state"], True, 3)
    assert world.events("audit")[-1][1]["subject"]["revision"] == 3
    assert len(world.events("purge")) == (action == "purge")


async def test_a_purge_whose_older_versions_fail_to_go_is_audited_at_its_rewrite(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def purge(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("The store did not answer.")

    monkeypatch.setattr(document_purge, "purge_documents", purge)
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    with pytest.raises(BackendUnavailableError):
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    ((_, audited),) = world.events("audit")
    assert (audited["subject"]["state"], audited["subject"]["revision"]) == ("purged", 3)


async def test_a_release_of_a_purged_item_is_refused(world: World) -> None:
    held = row(1, state="purged", sealed_span="")
    world.rows = {held["item_id"]: held}
    with pytest.raises(ValidationError) as caught:
        await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert caught.value.to_detail()["reason"] == "held_item_purged"
    assert world.events("insert") == world.events("audit") == []


async def test_a_repeated_release_answers_the_stored_state(world: World) -> None:
    held = row(1, state="released")
    world.rows = {held["item_id"]: held}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert (out.state, out.rewritten) == ("released", False)
    assert world.events("insert") == world.events("upsert") == []


@pytest.mark.parametrize("moved", ["revision", "race"])
async def test_a_moved_head_leaves_the_decision_to_the_next_write(world: World, moved: str) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER}", revision=3 if moved == "revision" else 2)}
    if moved == "race":
        world.upsert_error = HeadMoved("moved")
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert (out.state, out.rewritten, out.revision) == ("released", False, 0)
    assert world.events("insert")[0][0]["state"] == "released"
    assert len(world.events("upsert")) == (moved == "race")


async def test_an_unopenable_value_answers_a_configuration_fault_and_writes_nothing(
    world: World,
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.sealed_opens = False
    with pytest.raises(BackendUnavailableError) as caught:
        await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["retryable"]) == ("sealing_unavailable", False)
    assert "retry_after_s" not in detail
    assert caught.value.headers() is None
    assert world.events("insert") == world.events("audit") == []


async def test_a_purge_masks_and_deletes_the_versions_older_than_its_decision(
    world: World,
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    out = await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    # Each read is worded for a namespace admin, whom the op requires.
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)] * 2
    ((decision,),) = world.events("insert")
    assert (decision["state"], decision["sealed_span"], decision["preview"]) == ("purged", "", "")
    assert decision["decided_by"] == ""
    body, kwargs = world.events("upsert")[0]
    assert body.content == f"use {screen.mask('github_token')} here"
    assert (kwargs["review_route"], kwargs["carry_original"]) == ("internal:held-purge", False)
    path, recorded = world.events("removal")[0]
    assert path == "knowledge.source.held"
    assert recorded["body"]["item_id"] == held["item_id"] and recorded["body"]["below"] == 3
    order = [k for k, _ in world.log if k in ("removal", "insert", "purge", "drop", "removal_end")]
    assert order == ["insert", "removal", "purge", "drop", "removal_end"]
    # The holds are read before the decision, and again between the rewrite and the removal.
    reads = [k for k, _ in world.log if k in ("holds", "insert", "upsert", "removal")]
    assert reads == ["holds", "insert", "upsert", "holds", "removal"]
    # A held value's purge is no erasure's: it names no saga to raise a receipt.
    purge = ([URI], {"below_revision": {URI: 3}, "vectors": "now", "sagas": []})
    assert world.events("purge")[0] == purge
    # Only the versions older than the decision go.
    assert world.events("drop") == [(URI, held["match_hmac"], 101)]
    (removed,), kw = world.events("audit_removed")[0]
    assert (removed.cause, removed.older_versions, kw["pass_id"]) == (
        "held_purge",
        True,
        held["item_id"],
    )
    assert (out.state, out.rewritten, out.revision) == ("purged", True, 3)
    assert world.events("audit")[0][1]["subject"]["state"] == "purged"
    assert world.events("metric") == ["purged"]


async def test_a_purge_whose_rewrite_loses_a_race_keeps_its_decision(world: World) -> None:
    """Another write moves the head during the rewrite: the purge goes below the head it
    read, which the item's own row is at. The drop still stops at the decision's own
    version, never past it."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.upsert_error = HeadMoved("moved")
    out = await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    ((decision,),) = world.events("insert")
    assert decision["state"] == "purged"
    assert world.events("purge")[0][1]["below_revision"] == {URI: 2}
    assert world.events("drop") == [(URI, held["match_hmac"], 101)]
    assert (out.state, out.rewritten, out.revision) == ("purged", False, 2)


async def test_a_repeated_purge_finishes_what_an_interrupted_one_left(world: World) -> None:
    held = row(1, state="purged", sealed_span="", preview="")
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {screen.mask('github_token')} here", revision=3)}
    out = await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("upsert") == []
    assert world.events("purge")[0][1]["below_revision"] == {URI: 3}
    # No new decision: the drop stops at the stored one's version.
    assert world.events("drop") == [(URI, held["match_hmac"], 10)]
    assert (out.state, out.rewritten, out.revision) == ("purged", False, 3)


async def test_a_purge_of_a_released_item_is_refused(world: World) -> None:
    held = row(1, state="released")
    world.rows = {held["item_id"]: held}
    with pytest.raises(ValidationError) as caught:
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    assert caught.value.to_detail()["reason"] == "held_item_released"
    assert world.events("removal") == []


@pytest.mark.parametrize("confirm", [False, True])
async def test_a_purge_of_a_document_on_legal_hold_is_refused_and_writes_nothing(
    world: World, confirm: bool
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.on_hold = True
    with pytest.raises(LegalHoldError) as caught:
        await call(
            action="purge", item_id=held["item_id"], confirm=held["item_id"] if confirm else ""
        )
    assert caught.value.to_detail()["code"] == "LEGAL_HOLD"
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)]
    assert world.events("insert") == world.events("upsert") == world.events("removal") == []
    assert world.events("purge") == world.events("drop") == world.events("audit") == []


async def test_a_purge_a_hold_covers_before_its_delete_keeps_every_version_and_a_repeat_finishes_it(
    world: World,
) -> None:
    """The purge reads the holds again after its rewrite: a hold that covers the document
    there refuses the call with the decision and the masked head stored and audited, no
    removal journalled and no version deleted. The same call is refused before it writes
    while the hold stands, and deletes the versions once the hold is released."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.hold_after_rewrite = True
    confirmed = {"action": "purge", "item_id": held["item_id"], "confirm": held["item_id"]}
    with pytest.raises(LegalHoldError) as caught:
        await call(**confirmed)
    assert caught.value.to_detail()["code"] == "LEGAL_HOLD"
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)] * 2
    # A namespace source has no proof: the held row is not read again for the refusal.
    assert len(world.events("item")) == 1
    ((decision,),) = world.events("insert")
    assert decision["state"] == "purged" and len(world.events("upsert")) == 1
    assert world.events("removal") == world.events("purge") == world.events("drop") == []
    ((_, audited),) = world.events("audit")
    assert audited["subject"]["state"] == "purged"

    # The row and the head as the decision and the rewrite left them, the hold standing.
    world.rows = {held["item_id"]: row(1, state="purged", sealed_span="", preview="", version=101)}
    world.heads = {URI: head(f"use {screen.mask('github_token')} here", revision=3)}
    world.log.clear()
    with pytest.raises(LegalHoldError):
        await call(**confirmed)
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)]
    assert world.events("insert") == world.events("upsert") == world.events("removal") == []
    assert world.events("purge") == world.events("drop") == world.events("audit") == []

    world.on_hold = world.hold_after_rewrite = False
    world.log.clear()
    out = await call(**confirmed)
    assert (out.state, out.rewritten, out.revision) == ("purged", False, 3)
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)] * 2
    assert world.events("upsert") == []
    assert world.events("purge")[0][1]["below_revision"] == {URI: 3}
    assert world.events("drop") == [(URI, held["match_hmac"], 101)]


async def test_holds_unread_before_a_purges_delete_keep_every_version(world: World) -> None:
    """Holds that cannot be read at the purge's second read refuse the call as held, in
    words that hold once the decision is stored, with the default retry hint and no other
    key in the detail: the decision and the masked head are stored and audited, and no
    version is deleted."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.holds_unread_from = 2
    with pytest.raises(HoldsUnreadableError) as caught:
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    detail = caught.value.to_detail()
    assert detail["code"] == "HOLDS_UNREADABLE"
    assert detail["message"] == (
        "Loom couldn't check legal holds, so this call deleted no earlier version of the "
        "document. The held value is purged. Try again in a minute."
    )
    assert detail["retry_after_s"] == HoldsUnreadableError().to_detail()["retry_after_s"]
    assert set(detail) == {"code", "message", "retry_after_s"}
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)] * 2
    ((decision,),) = world.events("insert")
    assert decision["state"] == "purged" and len(world.events("upsert")) == 1
    assert world.events("removal") == world.events("purge") == world.events("drop") == []
    ((_, audited),) = world.events("audit")
    assert audited["subject"]["state"] == "purged"


async def test_holds_unread_before_a_purges_decision_answer_as_a_delete_and_write_nothing(
    world: World,
) -> None:
    """Holds that cannot be read at the purge's first read refuse the call in the hold
    read's own words, which every delete answers: only the second read is worded for
    what the call stored, and here nothing is."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.holds_unread_from = 1
    with pytest.raises(HoldsUnreadableError) as caught:
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    detail = caught.value.to_detail()
    # The stand-in's text, as the hold read raised it.
    assert (detail["code"], detail["message"]) == ("HOLDS_UNREADABLE", "unread")
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)]
    assert world.events("insert") == world.events("upsert") == world.events("removal") == []
    assert world.events("purge") == world.events("drop") == world.events("audit") == []


async def test_a_purge_reads_the_holds_before_its_decision_and_again_after_its_rewrites_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the document write itself: the first hold read stands before the decision,
    which empties the sealed copy; the rewrite's write then retires the held versions of
    the value's row and reads no hold; the second read stands before the delete of the
    document's versions. A hold that covers the document from the second read on refuses
    the call with the decision and the masked head stored and no version deleted."""

    async def opened() -> bool:
        return True

    async def hold_key() -> bytes:
        return b"k" * 32

    async def no_decisions(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def no_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def retire_absent(org: str, ns: str, kept: Any, **_: Any) -> None:
        world.log.append(("retire", dict(kept)))

    monkeypatch.setattr(writes, "handle_knowledge_upsert", REAL_UPSERT)
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", hold_key)
    monkeypatch.setattr(store, "decisions_for", no_decisions)
    monkeypatch.setattr(store, "held_by_ref", no_rows)
    monkeypatch.setattr(store, "stored_rows", no_rows)
    monkeypatch.setattr(store, "retire_absent", retire_absent)
    FakeLeases.install(monkeypatch)
    set_windows(monkeypatch, 300, 0.83)
    prior = head(f"use {PLACEHOLDER} here").model_copy(update={"doc_id": DOC_ID})
    # After the world's install: the purge reads its head through this store.
    documents = _Documents(monkeypatch, prior)
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.hold_from_read = 2

    with pytest.raises(LegalHoldError) as caught:
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])

    assert caught.value.to_detail() == {
        "code": "LEGAL_HOLD",
        "message": "on hold",
        "namespace": "docs",
        "held": [URI],
    }
    order = [k for k, _ in world.log if k in ("holds", "insert", "retire")]
    assert order == ["holds", "insert", "retire", "holds"]
    # The write keeps its tags, so it asks about no address: both reads are the purge's.
    assert world.events("holds") == [("acme", "docs", [URI], "delete", True)] * 2
    assert world.events("retire") == [{URI: ()}]
    ((decision,),) = world.events("insert")
    assert (decision["state"], decision["sealed_span"], decision["preview"]) == ("purged", "", "")
    (stored,) = documents.documents
    assert (stored["revision"], stored["content"]) == (
        3,
        f"use {screen.mask('github_token')} here",
    )
    assert world.events("removal") == world.events("purge") == world.events("drop") == []


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_no_decision_is_stored_while_a_replica_would_purge_it(
    world: World, action: str
) -> None:
    """A replica of the build before deletes decisions below a purge's floor: a release
    and a purge wait for the fleet, and a list does not."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.fleet_behind = {HELD_DECISIONS_MIGRATION}
    with pytest.raises(OverloadedError) as caught:
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert world.events("fleet") == [HELD_DECISIONS_MIGRATION]
    assert world.events("item") == world.events("insert") == world.events("audit") == []
    await call()
    assert world.events("fleet") == [HELD_DECISIONS_MIGRATION]


async def test_before_every_replica_screens_the_op_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(screening, "require_open", REQUIRE_OPEN)
    monkeypatch.setattr(screening, "screen_open", closed)
    with pytest.raises(OverloadedError) as caught:
        await call()
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert world.events("listed") == []


async def test_a_list_and_an_unconfirmed_release_or_purge_refuse_a_request_a_field_class_is_hidden_from(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the list, or a release or purge sent without its confirm, reads the
    source or names a document for a request a field class of the namespace is hidden
    from: an admin under an audience, an agent of a bot, a person whose call runs through
    a bot, or a person or a bot on a call a trusted caller carries; or when a call with no
    item id, a confirmed release, or the admin alone is refused for the class."""
    title = "Call with ACME-7"
    held = row(1, preview=f"{title} deploys with {PLACEHOLDER}")
    item_id = held["item_id"]
    world.rows = {item_id: held}
    world.labels = {URI: {"revision": 2, "title": title}}
    world.heads = {URI: head(f"{title} deploys with {PLACEHOLDER}")}
    parties_world(
        monkeypatch, [Declaration("docs", "customer", "customer_id", "facet:wiki/customer")]
    )

    alone = principal("admin", namespaces=("docs",), subject="ci", service_account=False)
    with acting_as(alone):
        world.pages = [[held]]
        (listed,) = (await call()).items
        assert (listed.title, listed.preview) == (title, held["preview"])
        with pytest.raises(ValidationError) as unconfirmed:
            await call(action="release", item_id=item_id)
    detail = unconfirmed.value.to_detail()
    assert (detail["code"], detail["document"]) == ("CONFIRM_REQUIRED", title)

    requests = await requests_with_another_party(
        monkeypatch, "knowledge.source.held", org="acme", namespace="docs"
    )
    sources_read: list[str] = []

    async def source_or_404(org: str, namespace: str, name: str) -> Any:
        sources_read.append(name)
        return world.src

    monkeypatch.setattr(app.source_ops, "_source_or_404", source_or_404)
    for auth, bound in requests:
        world.log.clear()
        sources_read.clear()
        with acting_as(auth), reach.bound(bound):
            for body in (
                {},
                {"action": "release", "item_id": item_id},
                {"action": "purge", "item_id": item_id, "confirm": "f" * 24},
            ):
                with pytest.raises(AuthInsufficientError) as refused:
                    await call(**body)
                assert refused.value.extra["reason"] == "field_class_not_granted"
                assert "ACME-7" not in refused.value.message
            # The refusal comes before the source is read and every read the world records.
            assert sources_read == [] and world.log == []
            with pytest.raises(ValidationError) as missing:
                await call(action="release")
            assert missing.value.to_detail()["reason"] == "item_id_missing"
            out = await call(action="release", item_id=item_id, confirm=item_id)
        assert out.state == "released"

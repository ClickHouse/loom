"""A source worker's put and put_batch on a source with an unfurl option, over the
in-memory registry and documents, each case through both ops unless it names one: the
stored copy quotes the page its link points to after its text, its sections bound to its
row; an unchanged resend fetches nothing, whatever the option says now; a new revision of
the same text keeps the copy's pages on put and quotes them again on put_batch; a page that
writes an erased person's form is left out and the item written without it, even where
the screen would mask the form, from the keep-out entries read for the item's own text,
and a keep-out that cannot be read fetches nothing; a value in a quoted page is masked
where the source's policy refuses, and one in the item's own text is still refused; a
batch screens its pages under the controls that fetched them; a value masked in a quoted
page keeps the original the copy carries; a slow healthy host defers what a batch's
deadline cannot fit and opens no breaker, on a clock that moves only while every task
waits, and an entry with nothing to fetch is written past it. Only the fetch and that
clock are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.core.ttl_cache import TtlCache
from server.knowledge.app import ingest_lane, screening
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.domain import convert
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.unfurl import Sections, StoredUnfurl, UnfurlConfig
from server.settings import settings
from tests.unit import test_keep_out_content as kept
from tests.unit import test_source_worker_ops as ops
from tests.unit import test_source_worker_put_batch as batches
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.test_bulk_screening import CLOUD
from tests.unit.test_bulk_screening import reads as reads  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.test_source_worker_put_batch import lane as lane  # the fixture

AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
HOST = "docs.example.com"
PAGE_URL = f"https://{HOST}/runbook"
ITEM = f"# Restart\n\nThe restart steps live at {PAGE_URL}."
PAGE = "Restart one zone at a time."
NAMED = "Questions go to ana@acme.com"
OPTION = StoredUnfurl(hosts=(HOST,)).json()
BOTH = pytest.mark.parametrize("batch", [False, True], ids=["put", "put_batch"])


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The source's controls with the unfurl option `option`, by default one that lists
    docs.example.com, under the secret policy `policy`; every page answers `text`, each
    fetch is recorded in `asked`, and the hosts' breakers start closed (`failures`)."""
    failures: TtlCache[tuple[str, str, str], int] = TtlCache(
        unfurl_app.BREAKER_OPEN_S, name="knowledge.unfurl_breakers"
    )
    state: dict[str, Any] = {
        "policy": "",
        "option": OPTION,
        "text": PAGE,
        "asked": [],
        "failures": failures,
    }

    async def controls_of(src: Any) -> Controls:
        return Controls(src.source_id, secret_policy=state["policy"], unfurl_json=state["option"])

    async def fetch(url: str, _cfg: UnfurlConfig, _timeout: float) -> unfurl_app.FetchOutcome:
        state["asked"].append(url)
        return unfurl_app.Page(AT, state["text"].encode(), "text", "utf-8")

    monkeypatch.setattr(turns.source_controls, "controls_of", controls_of)
    monkeypatch.setattr(unfurl_app, "_fetch", fetch)
    monkeypatch.setattr(unfurl_app, "BREAKERS", unfurl_app.HostBreaker(failures))
    monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
    turns._turn_controls.clear()
    yield state
    turns._turn_controls.clear()


def _set_option(pages: dict[str, Any], option: str) -> None:
    """The source's option changed: the next put reads it, as once the turn's 30 s pass."""
    pages["option"] = option
    turns._turn_controls.clear()


def _send(batch: bool, claim: str, *uploads: dict[str, Any]) -> list[tuple[str, str | None]]:
    """Each upload's status and address: all sent in one put_batch, or each by its own
    put."""
    if batch:
        return [(r.status, r.source_uri) for r in batches._batch(claim, *uploads).results]
    return [(a.status, a.source_uri) for a in (ops._put(claim, u) for u in uploads)]


def _erased(monkeypatch: pytest.MonkeyPatch, found: Any) -> tuple[list[str], list[list[str]]]:
    """The keep-out entries `found`, or the exception their read raises, as each op reads
    them: a put (`erased_whole_at`) and a batch (`erased_whole_among`); the reads of
    each."""
    return kept._erased(monkeypatch, found), batches._erased_among(monkeypatch, found)


def _sections(row: dict[str, Any]) -> Sections:
    sections = Sections.from_json(row["unfurl_json"], row["content"])
    assert sections is not None
    return sections


@BOTH
@pytest.mark.parametrize(
    "option",
    [OPTION, "", StoredUnfurl(hosts=(HOST,), per_item=1, max_chars=2_000).json()],
    ids=["same", "off", "new_limits"],
)
def test_a_write_quotes_the_linked_page_and_a_resend_fetches_nothing_whatever_the_option(
    world: ops._World, lane: ops._Library, pages: dict[str, Any], batch: bool, option: str
) -> None:
    """Fails when the copy does not quote the page after the item's text under its URL,
    when its sections are not bound to its row, when its description is not the item's,
    or when the same upload sent again fetches the page or writes the copy again, whatever
    its source's option says now: a change of the option applies at the item's next
    change."""
    src = world.assign()
    uri = assigned_uri(src.source_id, "page-1")
    claim = ops._claim().claim
    assert _send(batch, claim, ops._upload(text=ITEM)) == [("stored", uri)]
    row = lane.docs[uri]
    assert row["content"].startswith(f"{ITEM}\n\n> Unfurled from {PAGE_URL} at ")
    assert row["content"].endswith(f"> {PAGE}")
    sections = _sections(row)
    assert sections.item_text(row["content"]) == ITEM
    assert Sections.item_for(row["unfurl_json"], row["content_sha256"]) == sections.item_sha256
    assert row["description"] == convert.description_of(ITEM)
    assert pages["asked"] == [PAGE_URL]
    writes = lane.writes
    _set_option(pages, option)
    assert _send(batch, claim, ops._upload(text=ITEM)) == [("unchanged", uri)]
    assert (pages["asked"], lane.writes) == ([PAGE_URL], writes)


def test_a_batch_fetches_for_the_entries_it_writes_alone(
    world: ops._World, lane: ops._Library, pages: dict[str, Any]
) -> None:
    """Fails when an entry a batch leaves unchanged fetches its page again beside the
    entries the batch writes."""
    world.assign()
    claim = ops._claim().claim
    first = ops._upload(text=ITEM)
    assert batches._statuses(batches._batch(claim, first)) == ["stored"]
    answer = batches._batch(
        claim, first, ops._upload("page-2", text=ITEM), ops._upload("page-3", text=ITEM)
    )
    assert batches._statuses(answer) == ["unchanged", "stored", "stored"]
    assert pages["asked"] == [PAGE_URL] * 3


@BOTH
def test_a_new_revision_of_the_same_text_keeps_the_copys_pages(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    """Fails when a put of a new revision of the same text is not kept by `keeps_chunks`
    as the copy's row alone, with the copy's text and sections and no fetch, or when a put
    batch, which keeps no chunks, does not quote the page once into its one bulk write:
    either way the copy keeps its pages under the new revision."""
    src = world.assign()
    uri = assigned_uri(src.source_id, "page-1")
    claim = ops._claim().claim
    assert _send(batch, claim, ops._upload(text=ITEM)) == [("stored", uri)]
    held = dict(lane.docs[uri])
    kept_rows: list[bool] = []
    keeps_chunks = turns.keeps_chunks

    async def recorded(*args: Any, **kw: Any) -> bool:
        kept_rows.append(await keeps_chunks(*args, **kw))
        return kept_rows[-1]

    monkeypatch.setattr(turns, "keeps_chunks", recorded)
    writes = lane.writes
    answer = _send(batch, claim, ops._upload(revision="r2", text=ITEM))
    row = lane.docs[uri]
    assert json.loads(row["metadata"])["source_revision"] == "r2"
    assert (row["content"], row["unfurl_json"]) == (held["content"], held["unfurl_json"])
    if batch:
        assert (answer, kept_rows) == ([("stored", uri)], [])
        assert pages["asked"] == [PAGE_URL] * 2
        assert lane.writes == writes + 2  # one chunks insert, one documents commit
    else:
        assert (answer, kept_rows) == ([("unchanged", uri)], [True])
        assert pages["asked"] == [PAGE_URL]
        assert lane.writes == writes + 1  # the row alone


def test_a_slow_healthy_host_leaves_entries_for_the_resend_and_opens_no_breaker(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a host that answers every fetch in time, too slowly for a batch to quote
    all its entries before the deadline, has a link counted failed or its breaker opened,
    or when an entry written does not quote its page: the entries whose fetches would end
    past the deadline answer not_attempted, and the next batch, sending them again,
    writes them."""
    src = world.assign()
    cfg = UnfurlConfig(hosts=frozenset({HOST}), per_item=3, timeout_s=5, max_chars=1_000)
    monkeypatch.setattr(unfurl_app, "config_for", lambda _raw, *, where: cfg)
    monkeypatch.setattr(unfurl_app, "BATCH_UNFURL_S", 10)
    monkeypatch.setattr(unfurl_app, "BATCH_FETCHING", 8)

    async def slow(url: str, _cfg: UnfurlConfig, _timeout: float) -> unfurl_app.FetchOutcome:
        pages["asked"].append(url)
        await asyncio.sleep(3)
        return unfurl_app.Page(AT, PAGE.encode(), "text", "utf-8")

    # The unfurl step runs on a clock that moves only while every task waits, so the
    # fetches' sleeps alone decide which entries fit before the deadline, whatever the
    # load on the host running the test.
    clock = ManualClock()
    monkeypatch.setattr(unfurl_app, "monotonic", clock.monotonic)
    monkeypatch.setattr(ingest_lane, "monotonic", clock.monotonic)
    with_pages = ingest_lane._with_pages

    async def on_clock(*args: Any) -> Any:
        loop = asyncio.get_running_loop()
        clock.t = loop.time()  # the loop's timers set before keep their place
        with idle_time(loop, clock):
            return await with_pages(*args)

    monkeypatch.setattr(unfurl_app, "_fetch", slow)
    monkeypatch.setattr(ingest_lane, "_with_pages", on_clock)
    claim = ops._claim().claim
    fresh = (f"page-{n}" for n in itertools.count(1))
    resent: list[str] = []
    for _ in range(3):
        sent = resent + list(itertools.islice(fresh, 20 - len(resent)))
        answer = batches._batch(claim, *(ops._upload(d, text=ITEM) for d in sent))
        # Rounds of 8 fetches start at 0 s and 3 s; one at 6 s would end past the 10 s.
        assert batches._statuses(answer) == ["stored"] * 16 + ["not_attempted"] * 4
        for d in sent[:16]:
            sections = _sections(lane.docs[assigned_uri(src.source_id, d)])
            assert (len(sections.sections), dict(sections.skipped)) == (1, {})
        resent = sent[16:]
    assert len(pages["asked"]) == 48
    assert pages["failures"].get((ops.ORG, src.source_id, HOST), 0) == 0


def _chunk_classes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The `source_class` of each chunk of each chunk insert, as the library takes it."""
    inserts: list[list[str]] = []
    insert = ops.knowledge_repo.insert_chunks

    async def recorded(batch: Any, **kw: Any) -> int:
        inserts.append([str(r["source_class"]) for r in batch])
        return await insert(batch, **kw)

    monkeypatch.setattr(ops.knowledge_repo, "insert_chunks", recorded)
    return inserts


@BOTH
@pytest.mark.parametrize("change", ["unfurl_off", "link_dropped"])
def test_a_changed_item_that_quotes_no_page_keeps_none_of_its_copys(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
    change: str,
) -> None:
    """Fails when an item written again with no page quoted, its source's unfurl turned
    off or its link dropped, keeps a section of its copy: the text it now ends with, which
    the copy's quoted page ends with too, would stay external text naming a page the copy
    no longer quotes."""
    src = world.assign()
    uri = assigned_uri(src.source_id, "page-1")
    claim = ops._claim().claim
    assert _send(batch, claim, ops._upload(text=ITEM)) == [("stored", uri)]
    assert _sections(lane.docs[uri])
    if change == "unfurl_off":
        _set_option(pages, "")
        text = f"{ITEM}\n\n{PAGE}"
    else:
        text = f"# Restart\n\n{PAGE}"
    classes = _chunk_classes(monkeypatch)
    assert _send(batch, claim, ops._upload(revision="r2", text=text)) == [("stored", uri)]
    row = lane.docs[uri]
    assert (row["content"], row["unfurl_json"]) == (text, "")
    assert classes and "external" not in {c for chunks in classes for c in chunks}


@BOTH
def test_a_page_that_names_an_erased_person_is_left_out_of_the_write(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    """Fails when the keep-out reads the upload's own text alone and quotes a page that
    writes a form of the person an erasure erased the document for, when such a page
    keeps the upload out and retires its copy, or when the pages cost a read of the
    keep-out entries of their own: the copy is written without the page, its link counted
    failed, from the one read of each put or batch. A document the erasure did not erase
    whole quotes the page."""
    src = world.assign()
    uri = lane.seed(src.source_id, "page-1")
    at, among = _erased(monkeypatch, (kept._worker_entry(src, "page-1"),))
    pages["text"] = NAMED
    claim = ops._claim().claim
    other = assigned_uri(src.source_id, "page-2")
    answer = _send(
        batch, claim, ops._upload(revision="r2", text=ITEM), ops._upload("page-2", text=ITEM)
    )
    assert answer == [("stored", uri), ("stored", other)]
    row = lane.docs[uri]
    sections = _sections(row)
    assert (row["content"], sections.sections, dict(sections.skipped)) == (ITEM, (), {"failed": 1})
    assert lane.docs[other]["content"].endswith(f"> {NAMED}")
    assert lane.deletes == []
    assert (len(at), len(among)) == ((0, 1) if batch else (2, 0))


@BOTH
def test_an_unreadable_keep_out_fetches_no_page(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    """Fails when a page is fetched once the keep-out entries could not be read: the read
    released the turn's claim, so no write would commit."""
    src = world.assign()
    _erased(monkeypatch, RuntimeError("store down"))
    claim = ops._claim().claim
    with pytest.raises(LoomServerError) as refused:
        _send(batch, claim, ops._upload(text=ITEM), ops._upload("page-2", text=ITEM))
    assert refused.value.to_detail()["code"] == "CLAIM_LOST"
    assert pages["asked"] == [] and lane.copies(src.source_id) == []


@BOTH
def test_the_keep_out_reads_a_page_as_fetched(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    """Fails when the keep-out reads a page as the screen would mask it: a form of the
    erased person that the screen masks in a page still leaves the page out, as on a sync
    turn."""
    src = world.assign()
    uri = lane.seed(src.source_id, "page-1")
    _erased(monkeypatch, (kept._worker_entry(src, "page-1"),))
    pages["text"] = NAMED
    quoted = screening.quoted

    def masking(whole: screening.Screened, own: screening.Screened) -> screening.Screened:
        out = quoted(whole, own)
        return dataclasses.replace(out, content=out.content.replace("ana@acme.com", "[email]"))

    monkeypatch.setattr(screening, "quoted", masking)
    claim = ops._claim().claim
    assert _send(batch, claim, ops._upload(revision="r2", text=ITEM)) == [("stored", uri)]
    assert lane.docs[uri]["content"] == ITEM and lane.deletes == []


@BOTH
def test_a_secret_in_a_quoted_page_is_masked_where_the_policy_refuses(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    reads: list[list[str]],
    batch: bool,
) -> None:
    """Fails when a value in a page the upload quotes refuses the upload under a refuse
    policy, or is stored as read; a value in the upload's own text is still refused."""
    src = world.assign()
    uri = assigned_uri(src.source_id, "page-1")
    pages["policy"] = "refuse"
    pages["text"] = f"Deploy with the key {CLOUD} from the vault."
    claim = ops._claim().claim
    assert _send(batch, claim, ops._upload(text=ITEM)) == [("stored", uri)]
    row = lane.docs[uri]
    assert CLOUD not in row["content"]
    (s,) = _sections(row).sections
    block = row["content"][s.start : s.end]
    assert block.startswith(f"> Unfurled from {PAGE_URL} at ") and block.endswith("the vault.")
    own = ops._upload("page-2", text=f"{ITEM} Key {CLOUD}.")
    if batch:
        (r,) = batches._batch(claim, own).results
        assert (r.status, r.error_code, r.reason) == (
            "failed",
            "VALIDATION_FAILED",
            "secret_refused",
        )
    else:
        refused = ops._refused(lambda: ops._put(claim, own), "VALIDATION_FAILED")
        assert refused.extra["reason"] == "secret_refused"


def test_a_batch_screens_its_pages_under_the_controls_that_fetched_them(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch reads its source's controls again once its fetches end: the
    pages would be screened under controls other than those whose option fetched them,
    and a read failing then would end the batch at its first entry that quotes a page."""
    src = world.assign()
    fetch = unfurl_app._fetch

    async def unreadable(_src: Any) -> Controls:
        raise ControlsUnreadable("the controls row cannot be read")

    async def then_unreadable(url: str, cfg: UnfurlConfig, wait: float) -> unfurl_app.FetchOutcome:
        monkeypatch.setattr(turns.source_controls, "controls_of", unreadable)
        turns._turn_controls.clear()  # as once the turn's 30 s pass
        return await fetch(url, cfg, wait)

    monkeypatch.setattr(unfurl_app, "_fetch", then_unreadable)
    answer = batches._batch(ops._claim().claim, batches._entry("page-1", ITEM))
    assert batches._statuses(answer) == ["stored"]
    (s,) = _sections(lane.docs[assigned_uri(src.source_id, "page-1")]).sections
    assert (s.url, pages["asked"]) == (PAGE_URL, [PAGE_URL])


def test_past_the_deadline_a_batch_writes_the_entries_with_nothing_to_fetch_before_it(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when an entry with no link to fetch, none at all or none to a listed host, is
    not written once the batch's unfurl deadline has passed, when the first entry with one
    is fetched or written then, or when it, which is left for the worker's resend with
    every entry after it, is logged as the entry the batch failed at."""
    src = world.assign()
    monkeypatch.setattr(unfurl_app, "BATCH_UNFURL_S", 0)
    monkeypatch.setattr(unfurl_app, "BATCH_FETCHING", 1)
    claim = ops._claim().claim
    unlisted = batches._entry("page-2", "Notes live at https://other.example.com/notes.")
    with caplog.at_level(logging.INFO, logger=ingest_lane.__name__):
        answer = batches._batch(
            claim,
            batches._entry("page-1"),
            unlisted,
            batches._entry("page-3", ITEM),
            batches._entry("page-4"),
        )
    assert batches._statuses(answer) == ["stored", "stored", "not_attempted", "not_attempted"]
    assert pages["asked"] == []
    assert lane.docs[assigned_uri(src.source_id, "page-1")]["unfurl_json"] == ""
    sections = _sections(lane.docs[assigned_uri(src.source_id, "page-2")])
    assert (sections.sections, dict(sections.skipped)) == ((), {"not_allowlisted": 1})
    assert lane.copies(src.source_id) == [
        assigned_uri(src.source_id, d) for d in ("page-1", "page-2")
    ]
    (line,) = [r.getMessage() for r in caplog.records if "put_batch:" in r.getMessage()]
    assert "failed_at=- deferred_at=2" in line


ORIGINAL = {
    "blob_path": "originals/acme/page-1.pdf",
    "blob_size": 12,
    "blob_content_type": "application/pdf",
    "original_filename": "restart.pdf",
}


@BOTH
def test_a_value_masked_in_a_quoted_page_carries_the_copys_original(
    world: ops._World,
    lane: ops._Library,
    pages: dict[str, Any],
    reads: list[list[str]],
    batch: bool,
) -> None:
    """Fails when a value the screen masks in a page the upload quotes drops the original
    the copy carries: its bytes hold the item alone. A value masked in the upload's own
    text still drops it."""
    src = world.assign()
    pages["text"] = f"Deploy with the key {CLOUD} from the vault."
    claim = ops._claim().claim

    def write(document_id: str, text: str) -> str:
        uri = lane.seed(src.source_id, document_id, **ORIGINAL)
        upload = ops._upload(document_id, revision="r2", text=text)
        assert _send(batch, claim, upload) == [("stored", uri)]
        assert CLOUD not in lane.docs[uri]["content"]
        return lane.docs[uri]["blob_path"]

    assert write("page-1", ITEM) == ORIGINAL["blob_path"]
    assert write("page-2", f"{ITEM} Key {CLOUD}.") == ""

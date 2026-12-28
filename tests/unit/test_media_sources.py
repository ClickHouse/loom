"""A source's media items as ingestion jobs (server/knowledge/app/media_sources.py): what a
sync turn does with each listed item by its latest job, what it counts pending, the job row
a submit writes, where a job's write is charged and which source it writes for, the
governance the write runs under and how each refusal ends, the codes a mirrored source's
row shows, and the wait a store's or a budget's rate limit becomes."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest

from server.clients import recording, upstream_draw
from server.clients._vendor import CredentialRefused
from server.core import environment_tier, gcra, instances
from server.core.errors import ValidationError
from server.knowledge.app import (
    connected_accounts,
    ingest_jobs,
    media_sources,
    private_sync,
    source_sync,
    source_sync_mirror,
    source_sync_recording,
)
from server.knowledge.app import media as app_media
from server.knowledge.domain import media
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    assigned_uri,
    encode_assigned_source,
)
from server.knowledge.domain.document_gate import HeldDocument, held_record
from server.knowledge.domain.ingest_states import OPEN_STATES, JobFailed
from server.knowledge.domain.media import MediaSourceRef
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    turn_lease_name,
)
from server.knowledge.domain.transcript_upload import TranscriptUpload
from server.knowledge.store.documents import DocumentRow
from server.settings import settings

ORG, NS, SOURCE_ID = "acme", "eng", "src-1"
ADDRESS = "https://files.example.com/file/abc"
# The transcriber's route a turn read for the item's format, which `queue_item` takes.
ROUTE = cast(media.MediaCapabilities, object())


def _src(**kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="calls",
        kind="gdrive",
        source_id=SOURCE_ID,
        config={"folder_ids": ["f1"], "include": ["audio"]},
        items=[{"type": "folder", "id": "f1"}],
        credential_enc="",
        kind_options={},
        **kw,
    )


def _ref(revision: str = "r1", address: str = ADDRESS) -> MediaSourceRef:
    """The item at `address`, whose id is `abc` at ADDRESS and the last part of any other."""
    return MediaSourceRef(
        kind="gdrive",
        source_id=SOURCE_ID,
        item_id="abc" if address == ADDRESS else address.rsplit("/", 1)[-1],
        file_id="",
        revision=revision,
        size_bytes=1000,
        address=address,
    )


def _job(state: str, revision: str = "r1", code: str = "", **media_kw: Any) -> dict[str, Any]:
    return {
        "state": state,
        "error_code": code,
        "media": media.MediaJob(source=_ref(revision), **media_kw).to_json(),
        "updated_at": datetime.now(UTC).replace(tzinfo=None),
    }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source's latest jobs, the jobs submitted, and the fleet gate. The store's count
    of open items counts the open latest jobs and the submitted ones, and reads no job."""
    state: dict[str, Any] = {
        "jobs": {},
        "whole": True,
        "page": 1,
        "after": [],
        "reads": 0,
        "counts": 0,
        "submitted": [],
        "gate": True,
    }

    async def latest(
        org: str, namespace: str, source_id: str, *, after: str = "", limit: int
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """The lowest `limit` job URIs past `after`, as both stores read them; with
        `whole` off, `limit` is the store's bound however many jobs a test names."""
        state["reads"] += 1
        state["read_in"] = namespace
        state["after"].append(after)
        left = sorted(u for u in state["jobs"] if u > after)
        page = left if state["whole"] else left[: state["page"]]
        return {u: state["jobs"][u] for u in page}, len(page) == len(left)

    async def open_items(org: str, namespace: str, source_id: str) -> int:
        state["counts"] += 1
        state["counted_in"] = namespace
        held = {uri for uri, job in state["jobs"].items() if job["state"] in OPEN_STATES}
        return len(held | {row["source_uri"] for row in state["submitted"]})

    async def submit(row: dict[str, Any]) -> None:
        state["submitted"].append(row)

    async def fleet_at(n: int) -> bool:
        assert n == media.SOURCE_MEDIA_MIGRATION
        return state["gate"]

    monkeypatch.setattr(ingest_jobs, "latest_media_jobs", latest)
    monkeypatch.setattr(ingest_jobs, "open_media_items", open_items)
    monkeypatch.setattr(ingest_jobs, "submit", submit)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at)
    monkeypatch.setattr(media, "effective_max_seconds", lambda bound, route: bound)
    return state


def _queue(
    turn: source_sync.TurnResult,
    ref: MediaSourceRef | None = None,
    src: KnowledgeSource | None = None,
    *,
    rederive: bool = False,
) -> str:
    """The turn's outcome for the item `ref` names, listed at its revision."""
    ref = ref or _ref()
    f = {"id": ref.item_id, "modifiedTime": ref.revision}
    return asyncio.run(
        media_sources.queue_item(
            src or _src(),
            ref,
            fmt="audio",
            media_type="audio/mpeg",
            route=ROUTE,
            f=f,
            turn=turn,
            rederive=rederive,
        )
    )


# ---- the job's address ----------------------------------------------------------------


def test_a_job_address_names_the_source_and_no_word_of_the_item() -> None:
    uri = media.job_uri(SOURCE_ID, ADDRESS)
    assert uri == media.job_uri(SOURCE_ID, ADDRESS)
    assert uri.startswith(media.job_uri_prefix(SOURCE_ID))
    assert "files" not in uri and "abc" not in uri.removeprefix(media.job_uri_prefix(SOURCE_ID))
    assert uri != media.job_uri(SOURCE_ID, ADDRESS + "x")
    assert media.is_machine(media.machine_revision("2026-01-01T10:00:00Z"))
    assert not media.is_machine("2026-01-01T10:00:00Z")


# ---- a turn's listed items --------------------------------------------------------------


def _pending(turn: source_sync.TurnResult, src: KnowledgeSource | None = None) -> int | None:
    asyncio.run(media_sources.count_pending(src or _src(), turn))
    return turn.pending_transcription


def test_a_new_item_is_submitted_and_counted_pending(world: dict[str, Any]) -> None:
    turn = source_sync.TurnResult()
    assert _queue(turn) == "queued"
    assert _pending(turn) == 1
    [row] = world["submitted"]
    assert row["source_uri"] == media.job_uri(SOURCE_ID, ADDRESS)
    assert (row["namespace"], row["state"], row["stage"], row["format"]) == (
        NS,
        "pending",
        "transcribe",
        "audio",
    )
    assert (row["filename"], row["title"]) == ("", "")
    assert (row["actor"], row["source_class"]) == (SYNC_WORKER_ACTOR, "imported")
    assert row["content_type"] == "audio/mpeg"
    assert json.loads(row["options"]) == {}
    assert media.MediaJob.of(row["media"]).source == _ref()
    assert ADDRESS not in row["source_uri"]


def test_the_sources_jobs_are_read_once_a_turn(world: dict[str, Any]) -> None:
    turn = source_sync.TurnResult()
    _queue(turn)
    _queue(turn, _ref(address=ADDRESS + "/2"))
    # The first submit is in the turn's memo, so the same item is not submitted twice.
    _queue(turn)
    assert _pending(turn) == 2
    assert world["reads"] == 1
    assert len(world["submitted"]) == 2


def test_an_open_job_of_the_revision_counts_pending_and_submits_nothing(
    world: dict[str, Any],
) -> None:
    for state in ("pending", "processing"):
        world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job(state)}
        turn = source_sync.TurnResult()
        assert _queue(turn) == "queued"
        assert _pending(turn) == 1
    assert world["submitted"] == []


def test_a_new_revision_is_submitted_while_an_older_ones_job_is_open(
    world: dict[str, Any],
) -> None:
    """The queue runs the older job first, which the store's change ends; the new
    revision's job is the item's latest from then on, so no later turn submits it again."""
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("processing", revision="r0")}
    turn = source_sync.TurnResult()
    assert _queue(turn) == "queued"
    [row] = world["submitted"]
    assert media.MediaJob.of(row["media"]).source == _ref("r1")
    assert _queue(turn) == "queued"  # the memo holds the new job
    assert len(world["submitted"]) == 1 and _pending(turn) == 1


def test_a_job_queued_by_an_earlier_turn_counts_pending_until_it_ends(
    world: dict[str, Any],
) -> None:
    """A turn that lists no media item counts its source's open items with one count, and
    reads no job."""
    uri = media.job_uri(SOURCE_ID, ADDRESS)
    world["jobs"] = {uri: _job("pending"), uri + "x": _job("ready")}
    assert _pending(source_sync.TurnResult()) == 1
    world["jobs"] = {uri: _job("ready")}
    assert _pending(source_sync.TurnResult()) == 0
    assert (world["counts"], world["reads"]) == (2, 0)


def test_a_source_that_transcribes_nothing_reads_no_jobs(world: dict[str, Any]) -> None:
    docs = _src()
    docs.config["include"] = ["docs"]
    turn = source_sync.TurnResult()
    turn.pending_transcription = 7
    assert _pending(turn, docs) == 7
    crawl = dataclasses.replace(_src(), credential_mode="crawl")
    assert _pending(source_sync.TurnResult(), crawl) is None
    assert (world["counts"], world["reads"]) == (0, 0)
    assert media_sources.transcribes(_src())


def test_a_mirrored_sources_jobs_are_counted_in_the_mirror_its_turn_reached(
    world: dict[str, Any],
) -> None:
    src = _src(access=MIRRORED_ACCESS)
    turn = source_sync.TurnResult()
    assert _pending(turn, src) is None and world["counts"] == 0  # no mirror reached
    turn.mirror = "eng~m1"
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("pending")}
    assert _pending(turn, src) == 1
    assert world["counted_in"] == "eng~m1"


# Fails when an item whose job URI sorts past a page of the source's jobs is skipped, as
# the same items, by URI and not by need, then are on every turn while the jobs outnumber
# the page.
def test_an_item_past_a_page_of_jobs_reads_the_pages_up_to_its_own(
    world: dict[str, Any],
) -> None:
    """Both stores read the lowest job URIs a page at a time: the first page once a turn,
    and the next ones only for an item whose URI sorts past the last one read, so every
    item is judged by its own job and no page is read twice."""
    by_uri = {media.job_uri(SOURCE_ID, f"{ADDRESS}/{n}"): f"{ADDRESS}/{n}" for n in range(9)}
    first, below, second, third, past = (by_uri[u] for u in sorted(by_uri)[:5])
    world["whole"] = False
    world["jobs"] = {
        media.job_uri(SOURCE_ID, first): _job("pending", "r1"),
        media.job_uri(SOURCE_ID, second): _job("pending", "r1"),
        media.job_uri(SOURCE_ID, third): _job("failed", "r1", "no_speech"),
    }
    turn = source_sync.TurnResult()
    assert _queue(turn, _ref(address=first)) == "queued" and world["reads"] == 1
    assert _queue(turn, _ref(address=third)) == "given_up"  # its job is read, two pages on
    assert world["after"] == ["", *sorted(world["jobs"])[:2]]
    assert _queue(turn, _ref(address=second)) == "queued"  # open: a page read before holds it
    assert _queue(turn, _ref(address=below)) == "queued"  # no job: the pages hold past it
    assert _queue(turn, _ref(address=past)) == "queued"  # past every job: the read ended
    assert world["reads"] == 3 and turn.media_jobs_cut == "" and turn.skipped == 0
    sent = [media.MediaJob.of(r["media"]).source for r in world["submitted"]]
    assert sent == [_ref(address=below), _ref(address=past)]


def test_a_job_failed_at_this_revision_gives_the_item_up_with_its_code(
    world: dict[str, Any],
) -> None:
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("failed", code="no_speech")}
    turn = source_sync.TurnResult()
    assert _queue(turn) == "given_up"
    assert turn.reasons == {"transcription_failed:no_speech": 1}
    assert turn.waits["abc"][2] == "transcription_failed:no_speech"
    assert world["submitted"] == []


def test_a_job_the_stores_transcript_superseded_settles_the_item(world: dict[str, Any]) -> None:
    """The store's own copy was written first: no listing queues a job to replace it, at
    that revision; a new revision is queued as any is."""
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("ready", code="superseded")}
    for full in (False, True):
        turn = source_sync.TurnResult()
        turn.full = full
        assert _queue(turn) == "unchanged"
    assert world["submitted"] == []
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("ready", "r0", "superseded")}
    assert _queue(source_sync.TurnResult()) == "queued"


def test_a_copy_a_required_suite_held_is_recorded_held_until_the_suite_releases_it(
    world: dict[str, Any],
) -> None:
    """The ended job's hold is recorded as a turn's held write is, at the listed revision,
    with nothing queued on any listing, a full one included; the suite's release queues the
    item again, and a new revision is queued as any is."""
    held = HeldDocument(ADDRESS, "calls", 3, "missing", 0, 1, 0, "a" * 64)
    uri = media.job_uri(SOURCE_ID, ADDRESS)
    world["jobs"] = {uri: _job("failed", code="checks_required", held=held)}
    for full in (False, True):
        turn = source_sync.TurnResult()
        turn.full = full
        assert _queue(turn) == "held"
        assert turn.checks_held == {"abc": held_record(held, revision="r1")}
        assert turn.reasons == {source_sync.CHECKS_HELD_REASON: 1}
    assert world["submitted"] == []
    turn.checks_released = {"abc"}
    assert _queue(turn) == "queued"
    world["jobs"] = {uri: _job("failed", "r0", "checks_required", held=held)}
    assert _queue(source_sync.TurnResult()) == "queued"
    assert len(world["submitted"]) == 2


def test_a_copy_due_before_its_window_ends_is_transcribed_again_and_counted(
    world: dict[str, Any],
) -> None:
    """A rolling source's transcript due before its window ends: its job ended ready at
    the same revision, so a new one is submitted and counted queued, never re-derived
    (the job writes the copy later); listed again in the turn it is neither submitted
    nor counted twice."""
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("ready")}
    turn = source_sync.TurnResult()
    assert _queue(turn, rederive=True) == "queued"
    assert _queue(turn, rederive=True) == "queued"
    assert len(world["submitted"]) == 1
    assert (turn.rederive_queued, turn.rederived) == (1, 0)


def test_a_due_copy_whose_job_is_open_or_refused_is_not_counted_queued(
    world: dict[str, Any],
) -> None:
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("pending")}
    turn = source_sync.TurnResult()
    assert _queue(turn, rederive=True) == "queued"
    assert world["submitted"] == [] and turn.rederive_queued == 0
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("ready")}
    world["gate"] = False
    turn = source_sync.TurnResult()
    assert _queue(turn, rederive=True) == "skipped"
    assert world["submitted"] == [] and turn.rederive_queued == 0


@pytest.mark.parametrize(
    ("state", "revision", "is_open"),
    [("pending", "r1", True), ("ready", "r1", False), ("pending", "r0", False)],
)
def test_job_open_names_a_job_still_open_at_the_copy_s_revision(
    world: dict[str, Any], state: str, revision: str, is_open: bool
) -> None:
    """A due copy's sweep skips its lookup only while a job of its stored revision is open:
    one that ended, or one of another revision, leaves the copy to be looked up. The jobs
    are read once a turn, and not at all for a source that transcribes nothing."""
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job(state, revision)}
    turn = source_sync.TurnResult()
    for _ in range(2):
        assert asyncio.run(media_sources.job_open(_src(), turn, ADDRESS, "r1")) is is_open
    assert world["reads"] == 1
    docs = dataclasses.replace(_src(), config={"folder_ids": ["f1"], "include": ["docs"]})
    assert not asyncio.run(media_sources.job_open(docs, source_sync.TurnResult(), ADDRESS, "r1"))
    assert world["reads"] == 1


def test_a_job_failed_at_another_revision_is_submitted_again(world: dict[str, Any]) -> None:
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("failed", "r0", "no_speech")}
    turn = source_sync.TurnResult()
    assert _queue(turn) == "queued"
    assert len(world["submitted"]) == 1


def _expired_and_granted(turn: source_sync.TurnResult) -> source_sync.TurnResult:
    """The source's next full listing once the item's ended job expired, so the store
    reads it no more: its waits are the turn's, each given-up item granted one more try."""
    later = source_sync.TurnResult()
    later.full, later.waits = True, dict(turn.waits)
    assert source_sync.grant_retries(later, lambda _file_id, _reason: True) == 1
    return later


# Fails when a terminal failure is transcribed again, and paid for again, once its job
# expired: the item's wait entry is then all that names its code.
def test_an_item_given_up_for_good_stays_given_up_once_its_job_expired(
    world: dict[str, Any],
) -> None:
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("failed", code="no_speech")}
    turn = source_sync.TurnResult()
    assert _queue(turn) == "given_up"
    world["jobs"] = {}
    later = _expired_and_granted(turn)
    assert _queue(later) == "given_up"
    assert later.reasons == {"transcription_failed:no_speech": 1}
    assert later.waits == turn.waits
    assert world["submitted"] == []


@pytest.mark.parametrize(
    ("code", "listed"),
    [
        ("no_speech", "r2"),  # a new revision is transcribed as any is
        ("too_long", "r1"),  # its bound is not read: tried again, as a job with none is
        ("source_changed", "r1"),  # tried again a day after it ended
    ],
)
def test_an_item_whose_job_expired_is_submitted_unless_its_code_is_terminal_there(
    world: dict[str, Any], code: str, listed: str
) -> None:
    bound = settings.knowledge_stt_max_media_seconds if code == "too_long" else None
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("failed", code=code, bound=bound)}
    turn = source_sync.TurnResult()
    assert _queue(turn) == "given_up"
    world["jobs"] = {}
    assert _queue(_expired_and_granted(turn), _ref(listed)) == "queued"
    [row] = world["submitted"]
    assert media.MediaJob.of(row["media"]).source == _ref(listed)


def test_below_the_fleet_gate_nothing_is_queued(world: dict[str, Any]) -> None:
    world["gate"] = False
    turn = source_sync.TurnResult()
    assert _queue(turn) == "skipped"
    assert (turn.skipped, turn.reasons, _pending(turn), world["submitted"]) == (1, {}, 0, [])


@pytest.mark.parametrize(
    ("code", "setting", "raised"),
    [
        ("too_long", "knowledge_stt_max_media_seconds", 10_800),
        ("too_large", "knowledge_stt_max_media_bytes", 2 << 30),
    ],
)
def test_a_job_past_a_bound_is_submitted_again_once_the_bound_rose(
    world: dict[str, Any], settings_override: Any, code: str, setting: str, raised: int
) -> None:
    settings_override(**{setting: 7_200 if code == "too_long" else 1 << 30})
    bound = 7_200 if code == "too_long" else 1 << 30
    world["jobs"] = {media.job_uri(SOURCE_ID, ADDRESS): _job("failed", code=code, bound=bound)}
    turn = source_sync.TurnResult()
    turn.full = True
    assert _queue(turn) == "given_up"
    assert turn.reasons == {f"transcription_failed:{code}": 1}
    settings_override(**{setting: raised})
    turn = source_sync.TurnResult()
    assert _queue(turn) == "queued"
    assert len(world["submitted"]) == 1


def test_a_mirrored_sources_job_lives_in_its_mirror(world: dict[str, Any]) -> None:
    src = _src(access=MIRRORED_ACCESS, mirror="eng~m1")
    _queue(source_sync.TurnResult(), src=src)
    assert world["read_in"] == "eng~m1"
    assert world["submitted"][0]["namespace"] == "eng~m1"


# ---- what a mirrored source's row shows -------------------------------------------------


def test_a_mirrored_row_shows_codes_without_counts() -> None:
    turn = source_sync.TurnResult()
    assert source_sync.transcription_codes(_src(), turn, {}) == []
    turn.pending_transcription = 3
    for reason in ("no_extractor", "no_extractor", "transcription_failed:corrupt", "http_404"):
        turn.unconverted_for(reason)
    assert source_sync.transcription_codes(_src(), turn, {}) == [
        "no_extractor",
        "pending_transcription",
        "transcription_failed:corrupt",
    ]


@pytest.mark.parametrize(("transcribes", "shown"), [(True, ["pending_transcription"]), (False, [])])
def test_a_failed_turn_keeps_the_pending_code_its_row_showed_while_the_source_transcribes(
    transcribes: bool, shown: list[str]
) -> None:
    """A turn that failed before it counted (a fresh result) leaves the jobs it did not
    count running: the row keeps showing them pending, unless the source stopped
    transcribing."""
    src = _src()
    if not transcribes:
        src = dataclasses.replace(src, config={"folder_ids": ["f1"], "include": ["pdf"]})
    stored = {"transcription_codes": ["pending_transcription", "transcription_failed:corrupt"]}
    assert source_sync.transcription_codes(src, source_sync.TurnResult(), stored) == shown


def test_a_source_that_transcribes_nothing_shows_no_extractor_as_no_transcription() -> None:
    """A PDF no extractor reads is no untranscribed media: the row of a source that
    transcribes nothing never says so."""
    docs = dataclasses.replace(_src(), config={"folder_ids": ["f1"], "include": ["pdf"]})
    turn = source_sync.TurnResult()
    turn.unconverted_for("no_extractor")
    turn.unconverted_for("transcription_failed:unsupported_source")
    assert source_sync.transcription_codes(docs, turn, {}) == [
        "transcription_failed:unsupported_source"
    ]


@pytest.mark.parametrize(
    ("counted", "transcribes", "stored"),
    [(2, True, 2), (None, True, 5), (None, False, None)],
)
def test_only_a_source_that_transcribes_stores_its_pending_count(
    counted: int | None, transcribes: bool, stored: int | None
) -> None:
    """A Slack, tracker or document-only source answers no `pending_transcription`, and a
    source whose transcription was turned off drops the count it stored. A turn of a
    transcribing source that failed before it counted keeps the stored count, since the
    jobs it counts run on."""
    turn = source_sync.TurnResult()
    turn.pending_transcription = counted
    detail: dict[str, Any] = {"pending_transcription": 5}
    source_sync._record_turn(detail, turn, "2026-01-01T00:00:00Z", transcribing=transcribes)
    assert detail.get("pending_transcription") == stored


# ---- waits and refusals -----------------------------------------------------------------


def test_a_budget_refusal_waits_its_own_time() -> None:
    denied = upstream_draw.BudgetDenied(0.2, datetime.now(UTC), cast(gcra.DenyReason, "rate"))
    try:
        raise recording.RateLimited("listing: rate_limited", status=429) from denied
    except recording.RateLimited as e:
        assert media_sources.deferred_of(e).retry_after_s == 1.0
    denied.retry_after_s = 30.0
    try:
        raise recording.RateLimited("listing: rate_limited", status=429) from denied
    except recording.RateLimited as e:
        assert media_sources.deferred_of(e).retry_after_s == 30.0


def test_a_store_rate_limit_outside_a_paused_scope_waits_the_least_wait() -> None:
    e = recording.RateLimited("listing: rate_limited", status=429)
    assert media_sources.deferred_of(e).retry_after_s == app_media.MIN_WAIT.total_seconds()


def test_a_kind_with_no_reader_fails_before_any_read() -> None:
    ref = dataclasses.replace(_ref(), kind=cast(Any, "manifest"))
    with pytest.raises(JobFailed) as e:
        media_sources._adapter(ref)
    assert e.value.code == "unsupported_source"
    assert "unsupported_source" in media.CODE_TEXT


BY = media.TranscribedBy("local", "transducer-0.6b-int8", "cpu", ("word_times",), ())


def _transcribed_job() -> dict[str, Any]:
    record = media.MediaJob(seconds=60.0, transcribed_by=BY, source=_ref())
    return {"org": ORG, "namespace": NS, "format": "audio", "media": record.to_json()}


@pytest.fixture
def writable(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`write_job` on the source as registered, its turn lease and gate stubbed (`busy`:
    what entering them raises), with no copy at the item's address; each read of the
    stored transcript counted."""
    state: dict[str, Any] = {"busy": None, "reads": 0}

    async def source_of(job: Any, ref: MediaSourceRef) -> KnowledgeSource:
        return _src()

    @contextlib.asynccontextmanager
    async def write_turn(src: KnowledgeSource, job: Any) -> AsyncIterator[None]:
        if state["busy"] is not None:
            raise state["busy"]
        yield

    async def no_head(org: str, namespace: str, uri: str, **_: Any) -> None:
        return None

    monkeypatch.setattr(media_sources, "_source_of", source_of)
    monkeypatch.setattr(media_sources, "_write_turn", write_turn)
    monkeypatch.setattr(media_sources.documents, "get_one", no_head)
    return state


def _write_job(state: dict[str, Any], transcript: bytes) -> str:
    async def stored() -> bytes:
        state["reads"] += 1
        return transcript

    return asyncio.run(media_sources.write_job(_transcribed_job(), stored))


def test_a_transcript_the_upload_form_refuses_fails_the_write(writable: dict[str, Any]) -> None:
    with pytest.raises(JobFailed) as e:
        _write_job(writable, b"not json")
    assert e.value.code == "invalid_artifact"


def test_a_source_that_cannot_take_the_copy_reads_neither_the_transcript_nor_the_store(
    writable: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease and the gate come first, then the org's room for a new copy: a write that
    would wait reads no stored transcript and sends no store request, so a job held for
    days costs its source nothing."""
    from server.core import org_quota

    async def asked(src: KnowledgeSource) -> Any:
        raise AssertionError("the store was asked")

    monkeypatch.setattr(media_sources, "_drive_token", asked)
    writable["busy"] = media_sources.SourceBusy()
    with pytest.raises(media_sources.SourceBusy):
        _write_job(writable, b"{}")
    writable["busy"] = None

    async def full(org: str, unit: str, **_: Any) -> int:
        assert unit == org_quota.DOCUMENTS
        return 0

    monkeypatch.setattr(org_quota, "room", full)
    with pytest.raises(media_sources.SourceBusy):
        _write_job(writable, b"{}")
    assert writable["reads"] == 0


@pytest.mark.parametrize(
    ("raised", "becomes"),
    [
        (TimeoutError("checkout"), media_sources.SourceBusy),
        (connected_accounts.NotServing(), media_sources.SourceBusy),
        (ValidationError("the source credential mode is unavailable"), CredentialRefused),
    ],
)
def test_a_checkout_that_does_not_answer_waits_and_a_refused_one_fails(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, becomes: type[Exception]
) -> None:
    """A checkout timeout may pass, and so does a replica waiting for mirror readiness, so
    the paid transcript is kept and the job waits; an unavailable credential mode is the
    credential's refusal."""
    from server.knowledge.app import sources as source_ops

    async def credential_for(src: KnowledgeSource, *, deadline: float) -> Any:
        raise raised

    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    with pytest.raises(becomes):
        asyncio.run(media_sources._drive_token(_src()))


def test_resubmission_waits_a_day_after_the_end_on_a_full_listing() -> None:
    ended = _job("cancelled", code="source_changed")
    now = ended["updated_at"]
    later = now + media.RESUBMIT_AFTER + timedelta(seconds=1)
    kwargs = {"max_seconds": 60, "max_bytes": 10}
    assert not media.resubmits(ended, full=True, now=now, **kwargs)
    assert not media.resubmits(ended, full=False, now=later, **kwargs)
    assert media.resubmits(ended, full=True, now=later, **kwargs)
    # A code the media itself earned is never tried again at the same revision.
    assert not media.resubmits({**ended, "error_code": "no_speech"}, full=True, now=later, **kwargs)


# ---- the write: a copy already at the address -------------------------------------------


class _Reached(Exception):
    """The write went past its head check to the store."""


@pytest.fixture
def head(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The live copy at the item's address, by its store revision (None: no copy); the
    draw scope stubbed, and the store's first read refused with `_Reached`."""
    state: dict[str, Any] = {"revision": None}

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> DocumentRow | None:
        assert uri == ADDRESS
        state["read_in"] = namespace
        if state["revision"] is None:
            return None
        return DocumentRow(
            org=org,
            namespace=namespace,
            source_uri=uri,
            doc_id="d1",
            content="text",
            version=1,
            ingested_at=datetime.now(UTC),
            metadata=json.dumps({"source_revision": state["revision"]}),
        )

    async def reached(src: KnowledgeSource) -> Any:
        raise _Reached()

    monkeypatch.setattr(media_sources, "_scope", lambda src: contextlib.nullcontext())
    monkeypatch.setattr(media_sources.documents, "get_one", get_one)
    monkeypatch.setattr(media_sources, "_recording_session", reached)
    monkeypatch.setattr(media_sources, "_drive_token", reached)
    return state


async def _no_transcript() -> Any:
    """A stored transcript the adapter never looks into before its store reads."""
    return None


def _write(
    adapter: media_sources.MediaSource, ref: MediaSourceRef, src: KnowledgeSource | None = None
) -> str:
    none = cast(Any, None)
    return asyncio.run(adapter.write(src or _src(), ref, _no_transcript, none, none, job={}))


@pytest.mark.parametrize(
    ("stored", "titled"),
    [
        (None, True),
        (media.machine_revision("2026-01-01T10:00:00Z"), True),
        ("2026-01-01T10:00:00Z#meeting", True),
        ("2026-01-01T11:10:00Z", False),
    ],
)
def test_the_store_transcript_that_replaces_a_machine_copy_keeps_its_topic_title(
    stored: str | None, titled: bool
) -> None:
    """A machine copy was titled by its topic, as a meeting transcript's copy was: the
    store's transcript that replaces it keeps that title, and a cloud transcript's copy
    keeps its own."""
    prior = None if stored is None else {"source_revision": stored}
    assert source_sync_recording.titled_anew(prior) is titled


@pytest.mark.parametrize(
    ("stored", "superseded"),
    [
        (None, False),
        (media.machine_revision("2026-01-01T10:00:00Z"), False),
        ("2026-01-01T10:00:00Z", True),
        ("2026-01-01T10:00:00Z#meeting", True),
        ("", True),  # a revision that cannot be read may be the store's transcript
    ],
)
def test_a_store_transcript_at_the_address_keeps_a_meeting_from_its_machine_copy(
    head: dict[str, Any], stored: str | None, superseded: bool
) -> None:
    head["revision"] = stored
    ref = dataclasses.replace(_ref("2026-01-01T10:00:00Z"), kind="recording", file_id="a1")
    if superseded:
        assert _write(media_sources.RecordingMedia(), ref) == "superseded"
    else:
        with pytest.raises(_Reached):
            _write(media_sources.RecordingMedia(), ref)


@pytest.mark.parametrize(
    ("config", "host_key"),
    [
        ({"scope": "users", "users": ["ada@example.com"], "audience": "namespace"}, "a1b2c3d4"),
        ({"ids": ["84512345678"]}, ""),
    ],
)
def test_a_machine_copy_names_the_user_its_listing_named(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], host_key: str
) -> None:
    """A copy of a meeting a scope by user listed names that user, as its transcript copies
    do, so the store check judges it by the user; one of an id list names none."""

    async def zoom_recording(token: str, uuid: str) -> dict[str, Any]:
        return {"id": "84512345678", "topic": "Planning", "start_time": "2026-01-01T10:00:00Z"}

    monkeypatch.setattr(recording, "zoom_recording", zoom_recording)
    src = dataclasses.replace(
        _src(), kind="recording", config={"provider": "zoom", "transcribe": True} | config
    )
    ref = dataclasses.replace(
        _ref("2026-01-01T10:00:00Z"), kind="recording", file_id="a1", host_key=host_key
    )
    upload = TranscriptUpload("", None, "", (), (), 0)
    session = source_sync_recording.Session("zoom", "token")
    copy = asyncio.run(
        source_sync_recording.machine_copy(
            src, session, ref, upload, BY, media.coverage_of(60.0, ())
        )
    )
    assert copy is not None
    assert copy.item.metadata.get("source_host_key", "") == host_key
    assert copy.item.metadata[media.TRANSCRIBED_BY_KEY]["backend"] == "local"


@pytest.mark.parametrize(
    ("stored", "superseded"),
    [
        (None, False),
        ("2026-01-01T00:00:00.000Z", False),
        ("2026-02-01T00:00:00.000Z", True),
        ("", False),  # a revision that cannot be read shows no newer one
    ],
)
def test_a_newer_copy_of_a_drive_file_keeps_an_older_transcript_out(
    head: dict[str, Any], stored: str | None, superseded: bool
) -> None:
    head["revision"] = stored
    ref = _ref("2026-01-01T00:00:00.000Z")
    if superseded:
        assert _write(media_sources.DriveMedia(), ref) == "superseded"
    else:
        with pytest.raises(_Reached):
            _write(media_sources.DriveMedia(), ref)


@pytest.mark.parametrize("adapter", [media_sources.RecordingMedia(), media_sources.DriveMedia()])
def test_a_mirrored_sources_head_is_read_in_its_mirror(
    head: dict[str, Any], adapter: media_sources.MediaSource
) -> None:
    """A participants audience's or a mirrored Drive source's copy lives in the mirror: a
    store transcript there is found, never missed for one in the namespace."""
    head["revision"] = "2026-02-01T00:00:00.000Z"
    src = _src(access=MIRRORED_ACCESS, mirror=MIRROR)
    assert _write(adapter, _ref("2026-01-01T00:00:00.000Z"), src) == "superseded"
    assert head["read_in"] == MIRROR


# ---- where a job's write is charged, and the source it writes for ----------------------

MIRROR = "acl-" + "ab" * 12


def _ledger(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """What a write entered: each private ledger and each worker identity."""
    entered: list[tuple[str, ...]] = []

    @contextlib.asynccontextmanager
    async def mirror_costs(
        org: str, mirror: str, worker: str, *, source_id: str
    ) -> AsyncIterator[None]:
        entered.append(("costs", org, mirror, worker, source_id))
        yield

    def identity(name: str, *, org: str = "", namespace: str = "", fresh: bool = False) -> None:
        entered.append(("identity", name, org, namespace))

    monkeypatch.setattr(private_sync, "mirror_costs", mirror_costs)
    monkeypatch.setattr(source_sync_mirror, "set_worker_identity", identity)
    return entered


def _charged(job: dict[str, Any]) -> None:
    async def go() -> None:
        async with media_sources.charged_to(job):
            pass

    asyncio.run(go())


def test_a_job_in_a_mirror_is_charged_to_the_mirror_and_runs_as_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = _ledger(monkeypatch)
    media_json = media.MediaJob(source=_ref()).to_json()
    _charged({"org": ORG, "namespace": MIRROR, "media": media_json})
    assert entered == [
        ("costs", ORG, MIRROR, media_sources.MEDIA_WRITE_WORKER, SOURCE_ID),
        ("identity", media_sources.MEDIA_WRITE_WORKER, ORG, MIRROR),
    ]
    entered.clear()
    _charged({"org": ORG, "namespace": NS, "media": media_json})
    assert entered == []


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source as registered now, under the namespace a job's mirror belongs to, and
    that namespace's live mirror."""
    state: dict[str, Any] = {"source": _src(), "live": MIRROR}

    async def home_of(org: str, namespace: str) -> str:
        return NS

    async def names_by_id(org: str, ids: list[str], **_: Any) -> list[tuple[str, str, str]]:
        src = state["source"]
        return [] if src is None else [(src.source_id, src.namespace, src.name)]

    async def get_source(org: str, namespace: str, name: str, **_: Any) -> Any:
        return state["source"]

    async def live_mirror(org: str, namespace: str) -> str:
        return state["live"]

    monkeypatch.setattr(media_sources.mirrors, "home_of", home_of)
    monkeypatch.setattr(media_sources.mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(media_sources.store, "names_by_id", names_by_id)
    monkeypatch.setattr(media_sources.store, "get_source", get_source)
    return state


def _source_of(namespace: str, fmt: str = "audio") -> KnowledgeSource:
    job = {"org": ORG, "namespace": namespace, "format": fmt}
    return asyncio.run(media_sources._source_of(job, _ref()))


def test_a_job_writes_for_its_source_where_the_source_keeps_its_copies(
    registry: dict[str, Any],
) -> None:
    assert _source_of(NS) == _src()
    registry["source"] = _src(access=MIRRORED_ACCESS)
    assert _source_of(MIRROR).mirror == MIRROR


@pytest.mark.parametrize(
    ("held_in", "now"),
    [
        (NS, "mirrored"),  # an audience change added the source again
        (MIRROR, "namespace"),
        (MIRROR, "replaced"),  # the job's mirror went with its erasure
        (NS, "removed"),
        (NS, "another"),  # a source added again under the name
    ],
)
def test_a_job_whose_source_no_longer_keeps_its_copies_there_writes_nothing(
    registry: dict[str, Any], held_in: str, now: str
) -> None:
    registry["source"] = {
        "mirrored": _src(access=MIRRORED_ACCESS),
        "namespace": _src(),
        "replaced": _src(access=MIRRORED_ACCESS),
        "removed": None,
        "another": dataclasses.replace(_src(), source_id="src-2"),
    }[now]
    if now == "replaced":
        registry["live"] = "acl-" + "cd" * 12
    with pytest.raises(source_sync.SourceGone):
        _source_of(held_in)


@pytest.mark.parametrize(
    ("include", "kept"),
    [
        (["docs"], None),  # every media kind removed
        (["docs", "video"], "video"),  # the audio job's kind removed
    ],
)
def test_a_job_whose_source_no_longer_transcribes_its_media_ends_unread(
    registry: dict[str, Any], include: list[str], kept: str | None
) -> None:
    """Transcription turned off is a consent the source took back: a job queued before it
    ends at its next run, with no fetch and no write; a job of a kind still read goes on."""
    registry["source"] = dataclasses.replace(
        _src(), config={"folder_ids": ["f1"], "include": include}
    )
    with pytest.raises(source_sync.SourceGone):
        _source_of(NS, "audio")
    if kept is not None:
        assert _source_of(NS, kept).source_id == SOURCE_ID


def test_a_recording_job_ends_once_its_source_stops_transcribing(
    registry: dict[str, Any],
) -> None:
    on = {"provider": "zoom", "ids": ["84512345678"], "transcribe": True}
    recording_src = dataclasses.replace(_src(), kind="recording", config=on)
    registry["source"] = recording_src
    job = {"org": ORG, "namespace": NS, "format": "audio"}
    ref = dataclasses.replace(_ref(), kind="recording")
    assert asyncio.run(media_sources._source_of(job, ref)) == recording_src
    registry["source"] = dataclasses.replace(recording_src, config={**on, "transcribe": False})
    with pytest.raises(source_sync.SourceGone):
        asyncio.run(media_sources._source_of(job, ref))


# ---- a source whose sync is stopped: its tier held, or paused ---------------------------


def _tier_override(tier: str, deployment_tier: str) -> str:
    """The stored override a namespace admin records for the pair of tiers."""
    c = environment_tier.check(deployment_tier, tier, None)
    at = datetime(2026, 1, 2, tzinfo=UTC)
    o = environment_tier.grant(c, reason="kept for a drill", by="user:ann", at=at)
    return environment_tier.override_json(o)


_STAGING_OVERRIDE = _tier_override("staging", "production")
# What stops a source's sync on a `production` deployment, and what lets it run again: a
# tier that differs with no override for the pair, then an override for it; an override
# for another pair, then a matching tier; a pause, then a resume.
_STOPPED = [
    ({"tier": "staging"}, {"tier": "staging", "tier_override": _STAGING_OVERRIDE}),
    ({"tier": "development", "tier_override": _STAGING_OVERRIDE}, {"tier": "production"}),
    ({"paused": True}, {}),
]


def _stopped_src(fields: dict[str, Any], kind: str = "gdrive") -> KnowledgeSource:
    return dataclasses.replace(_src(), kind=kind, **fields)


@pytest.mark.parametrize(
    ("stopped", "running"), _STOPPED, ids=["tier", "another-pairs-override", "paused"]
)
def test_a_job_waits_while_its_sources_sync_is_stopped(
    registry: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    stopped: dict[str, Any],
    running: dict[str, Any],
) -> None:
    """Fails when the source a job reads again runs while its environment tier holds it or
    a namespace admin paused it, the two that stop its sync turns: the job waits
    (SourceBusy) and runs once the source syncs again. A source that no longer keeps the
    job's media ends it, held or not."""
    monkeypatch.setattr(settings, "environment_tier", "production")
    registry["source"] = _stopped_src(stopped)
    with pytest.raises(media_sources.SourceBusy):
        _source_of(NS)
    registry["source"] = _stopped_src(running)
    assert _source_of(NS) == registry["source"]
    registry["source"] = dataclasses.replace(
        _stopped_src(stopped), config={"folder_ids": ["f1"], "include": ["docs"]}
    )
    with pytest.raises(source_sync.SourceGone):
        _source_of(NS)


class _Recorder:
    """A kind's adapter that records each stream it opens and each copy it writes."""

    def __init__(self) -> None:
        self.opened: list[MediaSourceRef] = []
        self.written: list[MediaSourceRef] = []

    @contextlib.asynccontextmanager
    async def open(
        self, src: KnowledgeSource, ref: MediaSourceRef, *, job: Any
    ) -> AsyncIterator[Any]:
        self.opened.append(ref)
        yield object()

    async def write(self, src: KnowledgeSource, ref: MediaSourceRef, *_: Any, **__: Any) -> str:
        self.written.append(ref)
        return "written"


@pytest.mark.parametrize("kind", ["recording", "gdrive"])
@pytest.mark.parametrize(("stopped", "running"), [_STOPPED[0], _STOPPED[2]], ids=["tier", "paused"])
def test_a_stopped_sources_job_opens_no_media_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    stopped: dict[str, Any],
    running: dict[str, Any],
) -> None:
    """Both of a sync's job's steps read the source again before its kind's adapter runs:
    on a stopped source the media read opens no stream, so nothing is fetched from the
    store, and the write takes no lease and writes no copy. A recorder stands in for the
    kind's adapter, whose store requests `store_api` covers."""
    monkeypatch.setattr(settings, "environment_tier", "production")
    adapter, entered = _Recorder(), []
    ref = dataclasses.replace(_ref(), kind=cast(Any, kind))
    record = media.MediaJob(seconds=60.0, transcribed_by=BY, source=ref)
    job = {"org": ORG, "namespace": NS, "format": "audio", "media": record.to_json()}
    registered = {"source": _stopped_src(stopped, kind=kind)}

    async def now(job: Any, ref: MediaSourceRef) -> KnowledgeSource:
        return registered["source"]

    @contextlib.asynccontextmanager
    async def write_turn(src: KnowledgeSource, job: Any) -> AsyncIterator[None]:
        entered.append(src)
        yield

    async def stored() -> bytes:
        raise AssertionError("the transcript was read")

    async def read() -> None:
        async with media_sources.opened(job, ref):
            pass

    monkeypatch.setattr(media_sources, "MEDIA_SOURCES", {kind: adapter})
    monkeypatch.setattr(media_sources, "_registered", now)
    monkeypatch.setattr(media_sources, "_write_turn", write_turn)
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(read())
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(media_sources.write_job(job, stored))
    assert adapter.opened == adapter.written == [] and entered == []

    registered["source"] = _stopped_src(running, kind=kind)
    asyncio.run(read())
    assert asyncio.run(media_sources.write_job(job, stored)) == "written"
    assert adapter.opened == adapter.written == [ref] and entered == [registered["source"]]


# An assigned source's id: a UUID, as its encoding requires.
ASSIGNED_ID = "22222222-2222-4333-8444-555555555555"


def _assigned(*, tier: str = "", tier_override: str = "", paused: bool = False) -> KnowledgeSource:
    """A source assigned to a worker subject, its copies in NS, paused by its assignment."""
    config = AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="selected",
        changed_since=False,
        max_documents=100,
        paused=paused,
    )
    src = encode_assigned_source(
        org=ORG,
        namespace=NS,
        name="notes",
        source_id=ASSIGNED_ID,
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="page-1"),),
    )
    return dataclasses.replace(src, tier=tier, tier_override=tier_override)


@pytest.mark.parametrize(
    ("stopped", "running"),
    [
        ({"tier": "staging"}, {"tier": "staging", "tier_override": _STAGING_OVERRIDE}),
        ({"paused": True}, {}),
    ],
    ids=["tier", "paused"],
)
def test_a_stopped_sources_table_job_reads_no_upload_takes_no_lease_and_writes_nothing(
    registry: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    stopped: dict[str, Any],
    running: dict[str, Any],
) -> None:
    """A worker original's job (`TableMedia`) on the real registration read: while its
    source's tier holds it or its assignment is paused, the media read locates no upload
    and the write takes no turn lease, so nothing is transcribed or written; once released
    both run. The write past the lease (`_write_original`, which needs a whole worker's
    store) is stubbed."""
    from server.core import leases
    from server.knowledge.store import blobs

    monkeypatch.setattr(settings, "environment_tier", "production")
    calls: dict[str, list[Any]] = {"located": [], "leased": [], "written": []}
    sha = "cd" * 32
    ref = MediaSourceRef(
        kind=media_sources.TABLE,
        source_id=ASSIGNED_ID,
        item_id="page-1",
        file_id="11111111-2222-4333-8444-555555555555",
        revision="r1",
        size_bytes=4,
        address=assigned_uri(ASSIGNED_ID, "page-1"),
    )
    record = media.MediaJob(seconds=60.0, transcribed_by=BY, source=ref)
    job = {
        "org": ORG,
        "namespace": NS,
        "format": "audio",
        "media": record.to_json(),
        "sha256": sha,
        "ingestion_id": "job-1",
    }

    async def locate(org: str, namespace: str, digest: str, **_: Any) -> blobs.Stored:
        calls["located"].append(digest)
        return blobs.Stored(4, "")

    @contextlib.asynccontextmanager
    async def stream(*_: Any, **__: Any) -> AsyncIterator[AsyncIterator[bytes]]:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"\x00" * 4

        yield chunks()

    class Lease:
        @contextlib.asynccontextmanager
        async def renewed(self) -> AsyncIterator[None]:
            yield

    async def take(name: str, **_: Any) -> Lease:
        calls["leased"].append(name)
        return Lease()

    async def write_original(src: KnowledgeSource, *_: Any) -> str:
        calls["written"].append(src.source_id)
        return "written"

    async def stored() -> bytes:
        raise AssertionError("the transcript was read")

    async def read() -> int | None:
        async with media_sources.opened(job, ref) as media_stream:
            return media_stream.size

    monkeypatch.setattr(blobs, "locate", locate)
    monkeypatch.setattr(blobs, "stream", stream)
    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(media_sources, "_write_original", write_original)
    registry["source"] = _assigned(**stopped)
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(read())
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(media_sources.write_job(job, stored))
    assert calls == {"located": [], "leased": [], "written": []}

    registry["source"] = _assigned(**running)
    assert asyncio.run(read()) == 4
    assert asyncio.run(media_sources.write_job(job, stored)) == "written"
    leased = [turn_lease_name(ORG, NS, "notes")]
    assert calls == {"located": [sha], "leased": leased, "written": [ASSIGNED_ID]}


# ---- the write's governance -------------------------------------------------------------


class _Gate:
    """A turn gate, as `source_gate.bound` holds it."""


@pytest.fixture
def governed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A governed source's gate opened on its sync state, under a stubbed turn lease, and
    flushed after the write; the write records the gate bound around it and answers, or
    raises, `answer`."""
    from server.knowledge.app import discussion_writes, source_gate

    state: dict[str, Any] = {"gate": _Gate(), "bound": [], "flushed": [], "read": 0}
    state["answer"] = True

    @contextlib.asynccontextmanager
    async def lease(src: KnowledgeSource, worker: str) -> AsyncIterator[Any]:
        assert worker == media_sources.MEDIA_WRITE_WORKER
        yield object()

    async def current(src: KnowledgeSource) -> KnowledgeSource:
        return src

    async def read_states(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        state["read"] += 1
        return {}

    async def opened(src: KnowledgeSource, sync_state: Any) -> Any:
        if isinstance(state["answer"], source_gate.Blocked):
            raise state["answer"]
        return state["gate"]

    async def policy(src: KnowledgeSource, gate: Any) -> Any:
        return object()

    async def flush(gate: Any) -> None:
        state["flushed"].append(gate)

    async def write_item(src: KnowledgeSource, f: Any, item: Any, **_: Any) -> bool:
        state["bound"].append(source_gate.current())
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return bool(state["answer"])

    monkeypatch.setattr(source_sync, "source_turn", lease)
    monkeypatch.setattr(source_sync, "require_current", current)
    monkeypatch.setattr(source_sync, "governed", lambda src: True)
    monkeypatch.setattr(source_sync.store, "read_states", read_states)
    monkeypatch.setattr(source_sync, "_opened_gate", opened)
    monkeypatch.setattr(source_sync, "_screen_policy", policy)
    monkeypatch.setattr(source_gate, "flush", flush)
    monkeypatch.setattr(discussion_writes, "write_item", write_item)
    return state


def _governed_write() -> str:
    item = cast(Any, None)

    async def go() -> str:
        async with media_sources._write_turn(_src(), {"org": ORG, "namespace": NS}):
            return await media_sources._write_item(_src(), {"id": "abc"}, item, None)

    return asyncio.run(go())


def test_the_write_runs_under_the_sources_gate_and_flushes_it(governed: dict[str, Any]) -> None:
    assert _governed_write() == "written"
    assert governed["read"] == 1
    assert governed["bound"] == [governed["gate"]] and governed["flushed"] == [governed["gate"]]
    governed["answer"] = False  # the address is another writer's, or a rule kept it out
    assert _governed_write() == "refused"


def _refusals() -> list[tuple[Exception, str]]:
    from server.core.errors import (
        ChecksRequiredError,
        HoldsUnreadableError,
        QuotaExceededError,
        SecretRefusedError,
        ValidationError,
    )
    from server.knowledge.app import attribution_optout, source_gate, suppression
    from server.knowledge.domain.document_gate import HeldDocument
    from server.knowledge.domain.legal_holds import HoldsUnreadable
    from server.knowledge.domain.source_controls import BLOCK_REASONS, ControlsUnreadable
    from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
    from server.knowledge.domain.source_rules import RulesUnreadable

    busy = [
        source_gate.Blocked((BLOCK_REASONS[0],), (BLOCK_REASONS[0],)),
        attribution_optout.OptOutUnreadable(),
        suppression.SuppressionUnreadable(NS),
        ExclusionsUnreadable("unread"),
        RulesUnreadable("unread"),
        ControlsUnreadable("unread"),
        HoldsUnreadable(),
        HoldsUnreadableError("unread"),
        QuotaExceededError("documents", 10, 10, 1, "2026-01-01T00:00:00Z"),
    ]
    held = ChecksRequiredError([HeldDocument(ADDRESS, "calls", 1, "missing", 0, 0, 0, "a" * 64)])
    refused = [ValidationError("too many chunks"), SecretRefusedError(kinds=["api_key"])]
    return [(e, "busy") for e in busy] + [(held, "held")] + [(e, "refused") for e in refused]


@pytest.mark.parametrize(("raised", "ends"), _refusals(), ids=lambda v: type(v).__name__)
def test_each_refusal_of_the_write_ends_as_a_turn_ends_its_item(
    governed: dict[str, Any], raised: Exception, ends: str
) -> None:
    """What a turn leaves waiting makes the job wait (SourceBusy, nothing written, the gate
    not flushed); a required suite's hold, which lasts until an administrator acts, is
    no wait: it reaches the job, which ends on it (`ingest_run._write_source`); what the
    store refuses whatever the run ends it `refused`, never a retried failure that a
    later listing pays to transcribe again."""
    governed["answer"] = raised
    if ends in ("busy", "held"):
        with pytest.raises(media_sources.SourceBusy if ends == "busy" else type(raised)):
            _governed_write()
        assert governed["flushed"] == []
    else:
        assert _governed_write() == "refused"
        assert governed["flushed"] == [governed["gate"]]


def test_readiness_that_turns_not_green_in_the_commit_guard_makes_the_job_wait(
    governed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connected source's commit guard reads its standing, and so mirror readiness, again
    (`connected_accounts._require_serving`): readiness that turned not green after the
    write began is the wait one read before it is, so the job keeps its paid transcript
    and is never ended `write_refused`."""
    from server.knowledge.app import discussion_writes, mirror_readiness

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(mirror_readiness, "_kept", (float("inf"), True))

    async def write_item(src: KnowledgeSource, f: Any, item: Any, **_: Any) -> bool:
        monkeypatch.setattr(mirror_readiness, "_kept", (float("inf"), False))
        await connected_accounts._require_serving()  # what the commit guard's standing reads
        return True

    monkeypatch.setattr(discussion_writes, "write_item", write_item)
    with pytest.raises(media_sources.SourceBusy) as waited:
        _governed_write()
    assert isinstance(waited.value.__cause__, connected_accounts.NotServing)
    assert governed["flushed"] == []


def test_a_held_lease_or_an_undecided_gate_waits_before_the_write(
    governed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate opens with the lease, before the block reads anything: a blocked one and a
    turn holding the lease are a wait."""
    from server.core.leases import LeaseBusy
    from server.knowledge.app import source_gate
    from server.knowledge.domain.source_controls import BLOCK_REASONS

    governed["answer"] = source_gate.Blocked((BLOCK_REASONS[0],), (BLOCK_REASONS[0],))
    with pytest.raises(media_sources.SourceBusy):
        _governed_write()
    assert governed["bound"] == []

    @contextlib.asynccontextmanager
    async def held(src: KnowledgeSource, worker: str) -> AsyncIterator[Any]:
        raise LeaseBusy("knowledge-source:calls")
        yield  # pragma: no cover

    monkeypatch.setattr(source_sync, "source_turn", held)
    governed["answer"] = True
    with pytest.raises(media_sources.SourceBusy):
        _governed_write()
    assert governed["read"] == 1 and governed["bound"] == []


# ---- a store's or a budget's rate limit, through the adapters --------------------------


def _paused(budgets: Any, seconds: float) -> None:
    """Every budget the test draws on paused `seconds` from now: the broker refuses."""
    read = budgets.read

    async def paused(key: Any) -> tuple[Any, float]:
        state, now = await read(key)
        return dataclasses.replace(state, paused_until=max(state.paused_until, now + seconds)), now

    budgets.read = paused


@pytest.fixture
def store_api(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """The store's API, which answers every request 429 with Retry-After 120; the
    requests it got. The adapters' credentials and turn lease are stubbed."""
    from server.clients import gdrive
    from server.knowledge.app import sources as source_ops

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429, headers={"retry-after": "120"}, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def token(src: KnowledgeSource) -> str:
        return "tok"

    async def session(src: KnowledgeSource) -> Any:
        return type("Session", (), {"token": "tok"})()

    async def no_head(org: str, namespace: str, uri: str, **_: Any) -> None:
        return None

    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    monkeypatch.setattr(recording, "get_client", lambda: client)
    monkeypatch.setattr(source_ops, "credential_of", lambda src, **_: "")
    monkeypatch.setattr(media_sources, "_drive_token", token)
    monkeypatch.setattr(media_sources, "_recording_session", session)
    monkeypatch.setattr(media_sources.documents, "get_one", no_head)
    return sent


def _deferred(adapter: str, step: str) -> float:
    """How long the adapter's `step` (`open` or `write`) defers the job."""
    src = _src() if adapter == "gdrive" else dataclasses.replace(_src(), kind="recording")
    ref = dataclasses.replace(_ref(), kind=cast(Any, adapter), file_id="f1")
    reader = media_sources.MEDIA_SOURCES[adapter]
    none = cast(Any, None)

    async def go() -> None:
        if step == "open":
            async with reader.open(src, ref, job={}):
                pass
        else:
            await reader.write(src, ref, _no_transcript, none, none, job={})

    with pytest.raises(media_sources.Deferred) as e:
        asyncio.run(go())
    return e.value.retry_after_s


@pytest.mark.parametrize(
    ("adapter", "step"), [("gdrive", "open"), ("gdrive", "write"), ("recording", "open")]
)
def test_a_broker_refusal_defers_the_job_its_own_time_with_nothing_sent(
    store_api: list[httpx.Request], upstream_budgets: Any, adapter: str, step: str
) -> None:
    _paused(upstream_budgets, 45)
    assert _deferred(adapter, step) == pytest.approx(45, abs=1)
    assert store_api == []


@pytest.mark.parametrize(
    ("adapter", "step"), [("gdrive", "open"), ("gdrive", "write"), ("recording", "open")]
)
def test_a_store_rate_limit_defers_the_job_its_retry_after_and_pauses_the_next_run(
    store_api: list[httpx.Request], adapter: str, step: str
) -> None:
    assert _deferred(adapter, step) == pytest.approx(120, abs=1)
    assert len(store_api) == 1
    # The store's pause is the budget's: the next run inside it sends nothing.
    assert _deferred(adapter, step) == pytest.approx(120, abs=2)
    assert len(store_api) == 1

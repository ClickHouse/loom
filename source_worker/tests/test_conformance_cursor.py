"""The cursor steps of the `listing` and `list_changes` criteria, each on its recorded
pair under `fixtures/conformance/<word>-<step>/`: checkpoint replay and an expired
cursor; a future cursor, writes made while a listing is resumed, and the watermark the
sync engine keeps across a failed put. Around them: variants of a pair's recording, a
reader that reports documents gone as it resumes, an engine that moves its cursor past a
failed put, and a Loom that already holds the boundary edit."""

from __future__ import annotations

import dataclasses
import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from conformance_fakes import PAIRS, STEP_PAIRS, outcome, qualified, subject
from loom_source_worker import sync
from loom_source_worker.conformance import watermark
from loom_source_worker.conformance.fake_loom import MemoryLoom
from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.service_backend import ServiceBackend
from loom_source_worker.sync_types import Page, SourceReader


@pytest.mark.parametrize("pair", STEP_PAIRS)
async def test_the_meets_recording_passes_the_step(pair: str) -> None:
    word = pair.split("-")[0]
    result = await qualified(subject(PAIRS / pair / "meets"))
    assert outcome(result, word) == ("proven", "")


@pytest.mark.parametrize("pair", STEP_PAIRS)
async def test_the_breaks_recording_fails_the_step_with_its_rule(pair: str) -> None:
    expected = json.loads((PAIRS / pair / "breaks" / "expected_result.json").read_text())
    assert expected["word"] == pair.split("-")[0]
    result = await qualified(subject(PAIRS / pair / "breaks"))
    assert outcome(result, expected["word"]) == (expected["outcome"], expected["reason"])


def _variant(tmp_path: Path, pair: str, change: dict[str, Any]) -> Path:
    """A copy of the pair's `meets` recording whose manifest `expect` is updated."""
    copied = tmp_path / "fixtures"
    shutil.copytree(PAIRS / pair / "meets" / "fixtures", copied)
    manifest_file = copied / "manifest.json"
    manifest = json.loads(manifest_file.read_text())
    manifest["expect"] = {**manifest["expect"], **change}
    manifest_file.write_text(json.dumps(manifest))
    return copied


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        # A recorded id the resumed listing never reached.
        ({"ids": ["doc-0001", "doc-0002", "doc-0003", "doc-0004", "doc-0009"]}, "resume_skipped"),
        # An insert neither the rest of the listing nor the changes after it name.
        (
            {"concurrent": {"inserted": ["doc-0009"], "edited": [], "deleted": ["doc-0004"]}},
            "concurrent_missed",
        ),
    ],
)
async def test_a_concurrent_write_the_resumed_listing_misses_fails_it(
    tmp_path: Path, change: dict[str, Any], reason: str
) -> None:
    pair = PAIRS / "list_changes-concurrent" / "meets"
    copied = _variant(tmp_path, "list_changes-concurrent", change)
    result = await qualified(subject(pair, fixtures=copied))
    assert outcome(result, "list_changes") == ("failed", reason)


class _ReportsGone:
    """A reader whose listings resumed from a checkpoint report `gone` removed on each
    page; the rest is `inner`'s."""

    budgeted: ClassVar[bool] = False

    def __init__(self, inner: SourceReader, gone: list[str]) -> None:
        self._inner, self._gone = inner, gone

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        async for page in self._inner.list_since(checkpoint, full=full, deadline=deadline):
            yield dataclasses.replace(page, gone=self._gone) if checkpoint else page


@pytest.mark.parametrize(
    ("gone", "words", "expected"),
    [
        # A document the upstream still holds, whatever the spec claims.
        (["doc-0001"], ["list_changes", "removal_evidence"], ("failed", "resume_gone")),
        # One inserted while the listing was between its pages.
        (["doc-0005"], ["list_changes"], ("failed", "resume_gone")),
        # A deleted document, whatever the spec claims of its removals: whether the turn
        # acts on it is what `removal_evidence` proves.
        (["doc-0004"], ["list_changes"], ("proven", "")),
        (["doc-0004"], ["list_changes", "removal_evidence"], ("proven", "")),
        # A document removed before the recording, as a tombstone the listing names.
        (["doc-0099"], ["list_changes"], ("proven", "")),
    ],
)
async def test_a_document_the_resumed_listing_reports_gone_fails_it_only_while_held(
    gone: list[str], words: list[str], expected: tuple[str, str]
) -> None:
    claimed = subject(PAIRS / "list_changes-concurrent" / "meets", words=words)

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        return _ReportsGone(await claimed.make_reader(upstream, faults), gone)

    result = await qualified(dataclasses.replace(claimed, make_reader=make_reader))
    assert outcome(result, "list_changes") == expected


async def test_a_reader_that_raises_on_an_expired_cursor_fails_the_step(tmp_path: Path) -> None:
    pair = PAIRS / "listing-expired" / "meets"
    copied = tmp_path / "fixtures"
    shutil.copytree(pair / "fixtures", copied)
    # An answer the reader does not read as an expired cursor: it raises, not starts over.
    answer = copied / "ex" / "list-1.json"
    answer.write_text(answer.read_text().replace("Cursor expired", "Cursor unknown"))
    result = await qualified(subject(pair, fixtures=copied))
    assert outcome(result, "listing") == ("failed", "expired_cursor")


@pytest.mark.parametrize(
    ("gone", "expected"),
    [
        (["doc-0002"], ("failed", "expired_cursor")),
        # A document removed before the recording, as a tombstone the listing names.
        (["doc-0099"], ("proven", "")),
    ],
)
async def test_a_listing_started_over_fails_the_step_only_on_a_recorded_id_reported_gone(
    gone: list[str], expected: tuple[str, str]
) -> None:
    claimed = subject(PAIRS / "listing-expired" / "meets")

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        return _ReportsGone(await claimed.make_reader(upstream, faults), gone)

    result = await qualified(dataclasses.replace(claimed, make_reader=make_reader))
    assert outcome(result, "listing") == expected


@pytest.fixture
def looms(monkeypatch: pytest.MonkeyPatch) -> list[MemoryLoom]:
    """Each memory Loom a criterion makes, kept for the test."""
    made: list[MemoryLoom] = []

    def kept(**fields: Any) -> MemoryLoom:
        made.append(MemoryLoom(**fields))
        return made[-1]

    monkeypatch.setattr(watermark, "MemoryLoom", kept)
    return made


async def test_the_watermark_step_stops_the_cursor_before_a_failed_put(
    looms: list[MemoryLoom], backends: list[ServiceBackend]
) -> None:
    pair = PAIRS / "list_changes" / "meets"
    result = await qualified(subject(pair, backends))
    assert outcome(result, "list_changes") == ("proven", "")
    [loom] = looms
    ends = [at for at, commit in enumerate(loom.commits) if commit.done]
    first_turn, last_turn = loom.commits[: ends[0] + 1], loom.commits[ends[1] + 1 :]
    assert "doc-0004" not in {one for commit in first_turn for one in commit.put}
    assert first_turn[-1].checkpoint == first_turn[0].checkpoint != ""
    assert "doc-0004" in loom.held
    # The changed-since turn puts the document edited at the newest second read.
    assert "doc-0003" in {one for commit in last_turn for one in commit.put}


async def test_a_recording_that_does_not_set_watermark_skips_the_step(
    tmp_path: Path, looms: list[MemoryLoom]
) -> None:
    # One fetch an epoch, as the mapped recorder records, is too few for the sync turns.
    copied = _variant(tmp_path, "list_changes", {"watermark": False})
    for fetched in copied.glob("e*/fetch-*.json"):
        fetched.unlink()
    result = await qualified(subject(PAIRS / "list_changes" / "meets", fixtures=copied))
    assert outcome(result, "list_changes") == ("proven", "")
    assert looms == []


@pytest.mark.parametrize("change", [{"boundary_edited": None}, {"ids": []}])
async def test_a_watermark_without_its_boundary_edit_or_ids_refuses_the_manifest(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    copied = _variant(tmp_path, "list_changes", change)
    result = await qualified(subject(PAIRS / "list_changes" / "meets", fixtures=copied))
    assert outcome(result, "list_changes") == ("failed", "fixtures_manifest")


async def test_a_changed_since_turn_that_puts_no_boundary_edit_fails_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class HoldsTheEdit(MemoryLoom):
        """A Loom whose changed-since turn finds the boundary edit already held at its
        `e1` revision, so the turn does not put it."""

        async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
            if not self.full:
                self.held["doc-0003"] = "2026-03-04T09:00:00.600Z"
            return await super().stored(arguments)

    monkeypatch.setattr(watermark, "MemoryLoom", HoldsTheEdit)
    result = await qualified(subject(PAIRS / "list_changes" / "meets"))
    assert outcome(result, "list_changes") == ("failed", "skew")


async def test_an_engine_that_moves_its_cursor_past_a_failed_put_fails_the_watermark(
    monkeypatch: pytest.MonkeyPatch, backends: list[ServiceBackend]
) -> None:
    # The engine treats an unavailable channel as a refusal of the one document.
    monkeypatch.setattr(sync, "_ONE_PUT", sync._ONE_PUT | {"UNAVAILABLE"})
    result = await qualified(subject(PAIRS / "list_changes" / "meets", backends))
    assert outcome(result, "list_changes") == ("failed", "watermark")


@pytest.fixture
async def backends() -> Any:
    opened: list[ServiceBackend] = []
    yield opened
    for backend in opened:
        await backend.aclose()

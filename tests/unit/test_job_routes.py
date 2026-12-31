"""The format a queued job's extractor route is read by, and the routes a queue read leaves
out while their service is held: each held service's jobs and no other's, as
`extractors.endpoint_for` routes them, in Python and, under clickhouse-local, in the
ClickHouse statement itself; and what a pass's outcome names of a route."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import leases
from server.core.document_formats import (
    DEFAULT_FORMAT,
    KNOWN_FORMATS,
    MAIL_FORMAT,
    format_of,
    route_key,
    routing_media_type,
)
from server.knowledge.app import dependency_holds, extractors, ingest_jobs, ingest_run
from server.knowledge.domain import job_routes
from server.knowledge.store import ingestions
from server.knowledge.store.ingestions import Lane
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.held_routes_fake import CASES, CONTENT_TYPES, LANES, held_out

SHA = "a" * 64


def _held(settings_override: Any, case: str, lane: Lane) -> job_routes.HeldRoutes:
    routes, default, held = CASES[case]
    settings_override(document_extractor_url=default, document_extractors_json=json.dumps(routes))
    for url in held:
        dependency_holds.hold_service(url)
    return ingest_jobs.held_routes(lane)


@pytest.mark.parametrize("lane", list(LANES))
@pytest.mark.parametrize("case", list(CASES))
def test_a_queue_read_leaves_out_each_held_service_s_jobs_and_no_other(
    settings_override: Any, case: str, lane: Lane
) -> None:
    held = _held(settings_override, case, lane)
    for fmt in LANES[lane]:
        for ct in CONTENT_TYPES:
            routed_to_held = extractors.endpoint_for(fmt, ct) in CASES[case][2]
            assert held_out(held, fmt, ct) == routed_to_held, (fmt, ct)


def test_no_route_held_leaves_out_nothing(settings_override: Any) -> None:
    settings_override(document_extractor_url="http://word")
    assert ingest_jobs.held_routes(Lane.INGEST) == job_routes.NONE_HELD
    dependency_holds.hold_service("http://word")
    assert ingest_jobs.held_routes(Lane.INGEST).by_default == tuple(KNOWN_FORMATS)
    assert ingest_jobs.held_routes(Lane.TRANSCRIBE) == job_routes.NONE_HELD
    dependency_holds.service_answered("http://word")
    assert not ingest_jobs.held_routes(Lane.INGEST)


@pytest.mark.parametrize(
    ("given", "read"),
    [
        ("Text/CSV; charset=utf-8", "text/csv"),
        ("text/csv\t; charset=utf-8", "text/csv"),  # HTTP whitespace: space and tab
        (" \ttext/csv \t", "text/csv"),
        ("\x0btext/csv", "\x0btext/csv"),  # no other whitespace
        ("TEXT/MAR\u212aDOWN", "text/mar\u212adown"),  # ASCII letters alone lowered
    ],
)
def test_a_media_type_is_read_as_the_queue_statements_read_it(given: str, read: str) -> None:
    """The router's reading of a media type (`routing_media_type`) is the queue
    statements': its parameters dropped, spaces and tabs trimmed, ASCII letters
    lowercased."""
    assert routing_media_type(given) == read


@pytest.mark.parametrize(
    "key", ["text/csv\u00a0", "\ntext/csv", "TEXT/CSV", " text/csv; charset=utf-8"]
)
def test_a_route_key_and_a_format_read_a_media_type_as_an_earlier_build_did(key: str) -> None:
    """A route's key and a source's format read a media type with any whitespace trimmed
    and any letter lowercased, as an earlier build did: a key it accepted still routes,
    and a source's format is the one it read. The key a padded one normalizes to is
    plain, so routing matches it alike."""
    assert route_key(key) == "text/csv" == routing_media_type(route_key(key))
    assert format_of("upload", key) == "csv"
    assert route_key("TEXT/MAR\u212aDOWN") == "text/markdown"


def _row(n: int, fmt: str, content_type: str, lane: Lane) -> str:
    """A due job of its own namespace whose route is read by `fmt`: a document job's
    `route_format`, or a transcription's `format`."""
    stored, route = (fmt, "") if lane is Lane.TRANSCRIBE else ("", fmt)
    return (
        "INSERT INTO loom.knowledge_ingestions (org, namespace, ingestion_id, source_uri,"
        " upload_id, sha256, state, format, route_format, content_type, created_at,"
        f" updated_at, next_attempt_at, version) VALUES ('o', 'ns{n}',"
        f" '00000000-0000-0000-0000-{n:012d}', 'files/{n}',"
        f" '00000000-0000-0000-0001-{n:012d}', '{SHA}', 'pending', '{stored}', '{route}',"
        f" '{content_type}', now64(3) - 60, now64(3) - 10, now64(3) - 1, 2)"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("lane", list(LANES))
@pytest.mark.parametrize("case", list(CASES))
def test_the_clickhouse_queue_leaves_out_what_the_router_sends_to_a_held_service(
    settings_override: Any, case: str, lane: Lane
) -> None:
    held = _held(settings_override, case, lane)
    combos = [(fmt, ct) for fmt in LANES[lane] for ct in CONTENT_TYPES]
    ch = LocalCH(
        ddl("knowledge_ingestions"),
        *(_row(n, fmt, ct, lane) for n, (fmt, ct) in enumerate(combos)),
    )
    offered = asyncio.run(
        ingestions.due(1000, stale_after_s=120, refused=[], lane=lane, held=held, ch=ch)
    )
    got = {int(str(j["ingestion_id"])[-12:]) for j in offered}
    up = {n for n, (fmt, ct) in enumerate(combos) if not held_out(held, fmt, ct)}
    assert got == up
    assert bool(held) == (len(up) < len(combos))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_clickhouse_queue_offers_a_namespace_s_next_job_on_a_route_that_is_up(
    settings_override: Any,
) -> None:
    """Job 1, a Word file the held service takes, is its source's oldest: its namespace
    offers job 3, a PDF of another source, and job 2 still waits behind job 1 in theirs.
    Job 4, queued by an earlier build with no route format, is offered: the worker checks
    its route before it leases it."""
    held = _held(settings_override, "the default service", Lane.INGEST)

    def job(n: int, uri: str, route: str, created: int, ns: str = "ns") -> str:
        return (
            "INSERT INTO loom.knowledge_ingestions (org, namespace, ingestion_id, source_uri,"
            " upload_id, sha256, state, route_format, created_at, updated_at,"
            f" next_attempt_at, version) VALUES ('o', '{ns}', '00000000-0000-0000-0000-{n:012d}',"
            f" '{uri}', '00000000-0000-0000-0001-{n:012d}', '{SHA}', 'pending', '{route}',"
            f" now64(3) - {created}, now64(3) - 10, now64(3) - {created}, 2)"
        )

    ch = LocalCH(
        ddl("knowledge_ingestions"),
        job(1, "files/one.docx", "docx", 90),
        job(2, "files/one.docx", "docx", 60),
        job(3, "files/two.pdf", "pdf", 30),
        job(4, "files/old.docx", "", 30, ns="older"),
    )
    offered = asyncio.run(ingestions.due(8, stale_after_s=120, refused=[], held=held, ch=ch))
    assert sorted(int(str(j["ingestion_id"])[-12:]) for j in offered) == [3, 4]
    assert {j["route_format"] for j in offered} == {"pdf", ""}


@pytest.mark.parametrize(
    ("job", "route"),
    [
        ({"filename": "deck.pdf"}, "pdf"),
        ({"filename": "notes", "content_type": "text/csv; charset=utf-8"}, "csv"),
        ({"filename": "a.bin", "options": json.dumps({"format": "docx"})}, "docx"),
        ({"filename": "call.vtt"}, ""),  # the server converts a transcript
        ({"filename": "call.transcript.json"}, ""),
        ({"filename": "old.doc"}, ""),  # refused by name: no route
        ({"filename": "a.md", "options": json.dumps({"format": "nope"})}, ""),
        ({"filename": "call.bin", "format": "audio", "content_type": "audio/mpeg"}, "audio"),
        ({"filename": "deck.pdf", "format": "pdf"}, "pdf"),  # the format a run saved
    ],
)
def test_a_job_s_route_format_is_what_its_run_routes_by(
    job: dict[str, Any], route: str, settings_override: Any
) -> None:
    settings_override(
        document_extractor_url="http://word",
        document_extractors_json=json.dumps({"audio": "http://stt"}),
    )
    full = {"content_type": "", "options": "{}", "format": "", "transcript_sha256": "", **job}
    assert job_routes.route_format(full) == route
    expected = extractors.endpoint_for(route, full["content_type"]) if route else ""
    assert ingest_run.route_of(full) == expected


def test_a_mail_files_job_declaring_no_format_reads_it_as_text() -> None:
    """A build that threads mail declares `mail` on its job, so a mail file's job that
    declares none is an older build's, which read the file as text."""
    declared = job_routes.job_declared_format
    assert declared("box.mbox", "application/mbox", "") == DEFAULT_FORMAT
    assert declared("thread", "message/rfc822", "") == DEFAULT_FORMAT
    assert declared("box.mbox", "", MAIL_FORMAT) == MAIL_FORMAT
    assert declared("box.mbox", "", "markdown") == "markdown"
    assert declared("notes.md", "", "") == ""


def test_a_pass_outcome_names_each_route_s_host_without_its_credentials() -> None:
    passed = Counter({"http://user:secret@host:9000": 2, "https://stt.example/v1": 1})
    assert ingest_jobs.held_outcome(passed) == {
        "passed_over": 3,
        "held_route": "host:9000,stt.example",
    }
    assert ingest_jobs.held_outcome(Counter()) == {"passed_over": 0, "held_route": ""}


def _older_job(**fields: Any) -> dict[str, Any]:
    """A Word job an earlier build queued with no route format, as the store keeps it."""
    return ingestions.ingestion_row(
        **{
            "org": "o",
            "namespace": "ns",
            "ingestion_id": "00000000-0000-0000-0000-000000000001",
            "source_uri": "files/a.docx",
            "upload_id": "00000000-0000-0000-0001-000000000001",
            "sha256": SHA,
            "state": "pending",
            "filename": "a.docx",
            **fields,
        }
    )


@pytest.mark.parametrize(
    ("free", "stored", "filled"),
    [
        (True, {}, True),
        (True, {"state": "processing"}, True),  # a crashed run's, due again
        (False, {}, False),  # another holder has its lease: a run of it
        (True, {"state": "ready"}, False),  # it ended since the queue read
        (True, {"state": "failed"}, False),
        (True, {"route_format": "docx"}, False),  # filled since the queue read
        (True, None, False),  # gone since the queue read (an erasure, the expiry)
    ],
    ids=["pending", "stale", "leased", "ended", "failed", "filled", "gone"],
)
def test_a_clickhouse_fill_writes_only_an_open_job_with_none_under_its_lease(
    monkeypatch: pytest.MonkeyPatch, free: bool, stored: dict[str, Any] | None, filled: bool
) -> None:
    """The fill takes the job's lease, reads the job again under it and writes its route
    format alone, its `updated_at` kept, only while it is open with none: nothing is read
    while another holder has the lease, and nothing written once the job ended, was
    filled or is gone since the queue read. A lease taken is released."""
    queued = _older_job()
    # Saved long before the fill, so a write that took a fresh time would show.
    current = (
        None if stored is None else {**_older_job(**stored), "updated_at": datetime(2026, 1, 1)}
    )
    taken: list[str] = []
    released: list[str] = []
    reads: list[tuple[str, str, str]] = []
    inserted: list[dict[str, Any]] = []

    async def take(name: str, **_: Any) -> Any:
        if not free:
            return None
        taken.append(name)

        async def release() -> None:
            released.append(name)

        return SimpleNamespace(release=release)

    async def get_ingestion(org: str, namespace: str, ingestion_id: str) -> dict[str, Any] | None:
        reads.append((org, namespace, ingestion_id))
        return None if current is None else dict(current)

    async def insert_ingestion(row: dict[str, Any]) -> None:
        inserted.append(row)

    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(ingestions, "get_ingestion", get_ingestion)
    monkeypatch.setattr(ingestions, "insert_ingestion", insert_ingestion)
    asyncio.run(ingest_jobs.fill_route_format(queued))

    name = ingest_jobs.lease_name(queued["ingestion_id"])
    assert (taken, released) == (([name], [name]) if free else ([], []))
    assert reads == [("o", "ns", queued["ingestion_id"])] * int(free)
    if not filled:
        assert inserted == []
        return
    assert current is not None
    (row,) = inserted
    assert row["version"] > current["version"]
    assert {**row, "version": 0} == {**current, "route_format": "docx", "version": 0}

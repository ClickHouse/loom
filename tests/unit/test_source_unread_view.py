"""What `knowledge.source.list` and `knowledge.source.inspect` serve of a listing's unread
record: namespace admins alone see it, the shared part, byte-identical whether or not the
listing noted private entries, and of a source whose every item is private only
`private_only`, with no read; no caller is shown the private part, and the mirror is never
read for it; a failed read answers null, noted."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import mirrors, source_passes, source_unread
from server.knowledge.domain.source_unread import Part, PersonLine, Summary
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.observability import degradations

OP = "knowledge.source.inspect"
MIRROR = "acl-0123456789abcdef01234567"
SEEN = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
SHARED = Part(
    counts={"excluded": 2},
    person=(PersonLine("e-old", "2026-01-05T09:00:00+00:00", 1),),
)
PRIVATE = Part(
    counts={"excluded": 1, "acl_stale": 4},
    truncated=True,
    person=(PersonLine("e-mirror", "2025-12-01T09:00:00+00:00", 1),),
)


def _src(name: str, sid: str, **over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "handbook",
        "name": name,
        "kind": "gdrive",
        "source_id": sid,
        **over,
    }
    return KnowledgeSource(**fields)


WIKI = _src("wiki", "11111111-2222-4333-8444-555555555555")
# Its listing lives in the mirror.
DRIVE = _src("drive", "21111111-2222-4333-8444-555555555555", access=MIRRORED_ACCESS)
DECKS = _src("decks", "41111111-2222-4333-8444-555555555555", access=MIRRORED_ACCESS)
# Mirrored copies, its listing in the namespace row.
PAGES = _src("pages", "31111111-2222-4333-8444-555555555555", kind="notion", access=MIRRORED_ACCESS)
# Private channels whose copies every reader of the namespace reads: no channel id is theirs.
CHAT = _src(
    "chat",
    "51111111-2222-4333-8444-555555555555",
    kind="slack",
    kind_options={"private_channels": {"access": "namespace"}},
)


def _detail(private: Part | None = None, *, shared: Part = SHARED) -> dict[str, Any]:
    summary = Summary("pass-1", "2026-12-20T08:00:00+00:00", shared, private or Part())
    return {"unread": summary.stored()}


def _private_detail() -> dict[str, Any]:
    """A summary of a source whose every item is private: its shared part is empty."""
    return _detail(PRIVATE, shared=Part())


def _row(address: str, *, private: bool = False) -> dict[str, Any]:
    return {
        "namespace": MIRROR if private else "handbook",
        "reason": "excluded",
        "rule_id": "r-1",
        "address": address,
        "item_key": "",
        "item_private": private,
        "seen_at": SEEN,
    }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace's mirror and the sync states it keeps by source id; each read is
    logged in `reads`, the sampled rows' read failing with `fail`. `rows` are the sampled
    rows each namespace holds."""
    state: dict[str, Any] = {
        "mirror": MIRROR,
        "states": {},
        "rows": {"handbook": [_row("https://docs.example.com/a")]},
        "reads": [],
        "fail": False,
    }

    async def live_mirror(org: str, namespace: str) -> str:
        state["reads"].append(("mirror", namespace))
        return str(state["mirror"])

    async def read_states(org: str, namespace: str, sources: dict[str, str]) -> Any:
        state["reads"].append(("states", namespace, sorted(sources)))
        return {
            sid: {"state_value": "ok", "detail": json.dumps(d)}
            for sid, d in state["states"].items()
            if sid in sources
        }

    async def read_listing(
        org: str, namespaces: list[str], source_id: str, listing_id: str
    ) -> list[dict[str, Any]]:
        state["reads"].append(("rows", sorted(namespaces)))
        if state["fail"]:
            raise RuntimeError("down")
        return [r for ns in namespaces for r in state["rows"].get(ns, [])]

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(source_passes.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(source_passes.source_store, "read_states", read_states)
    monkeypatch.setattr(source_unread.store, "read_listing", read_listing)
    return state


async def _answers(
    srcs: list[KnowledgeSource],
    details: dict[str, dict[str, Any]],
    *,
    admin: bool = True,
    rows: bool = False,
) -> dict[str, Any]:
    """`answers` as list and inspect call it."""

    async def administers(src: KnowledgeSource) -> bool:
        return admin

    return await source_unread.answers(
        srcs, details, admin=administers, op=OP, counted=True, rows=rows
    )


def _dump(found: dict[str, Any]) -> dict[str, Any]:
    return {k: v.model_dump_json() if v is not None else None for k, v in found.items()}


async def test_a_viewer_who_administers_no_source_gets_nothing_and_causes_no_read(
    world: dict[str, Any],
) -> None:
    found = await _answers([WIKI, DRIVE], {"wiki": _detail()}, admin=False, rows=True)
    assert found == {}
    assert world["reads"] == []


async def test_an_admin_sees_the_shared_part_byte_identical_with_and_without_private_entries(
    world: dict[str, Any],
) -> None:
    before = _dump(await _answers([WIKI], {"wiki": _detail()}, rows=True))
    world["rows"][MIRROR] = [_row("https://docs.example.com/private", private=True)]
    after = _dump(await _answers([WIKI], {"wiki": _detail(PRIVATE)}, rows=True))
    assert after == before
    out = json.loads(after["wiki"])
    assert out["counts"] == {"excluded": 2} and out["truncated"] is False
    assert out["private_only"] is False
    assert [i["entry_id"] or i["address"] for i in out["items"]] == [
        "e-old",
        "https://docs.example.com/a",
    ]
    # The mirror is never read.
    assert {r[0] for r in world["reads"]} == {"rows"}
    assert ("rows", [MIRROR, "handbook"]) not in world["reads"]


async def test_an_admin_is_told_a_private_source_s_record_is_shown_to_no_one_with_no_read(
    world: dict[str, Any],
) -> None:
    """Fails when an admin is answered an empty record, which reads as every item read, for
    a source whose every item is private, or when that answer reads or depends on the
    record: a mirrored source, and one that reads private channels."""
    srcs = [DRIVE, PAGES, CHAT]
    details = {"pages": _private_detail(), "chat": _private_detail()}
    world["states"] = {DRIVE.source_id: _private_detail()}
    with_entries = _dump(await _answers(srcs, details, rows=True))
    world["states"], world["fail"] = {}, True
    assert _dump(await _answers(srcs, {}, rows=True)) == with_entries
    assert world["reads"] == []
    for name in ("drive", "pages", "chat"):
        out = json.loads(with_entries[name])
        assert out["private_only"] is True
        assert (out["listing_id"], out["at"], out["counts"], out["items"]) == ("", "", {}, [])


async def test_a_failed_read_answers_null_noted_and_leaves_other_sources(
    world: dict[str, Any],
) -> None:
    world["fail"] = True
    details = {"wiki": _detail(), "pages": _private_detail()}
    with degradations.scoped():
        found = await _answers([WIKI, PAGES], details, rows=True)
        noted = degradations.current()
    assert found["wiki"] is None
    assert found["pages"] is not None and found["pages"].private_only is True
    assert any("unread_failed" in n for n in noted)


async def test_an_inspect_that_reads_fewer_rows_than_the_listing_stored_answers_truncated(
    world: dict[str, Any],
) -> None:
    """Fails when inspect answers a record whose rows expired, 30 days after its listing,
    as a sample that leaves nothing out."""
    detail = _detail(shared=Part(counts={"excluded": 2}, stored_rows=1))
    found = await _answers([WIKI], {"wiki": detail}, rows=True)
    assert found["wiki"] is not None and found["wiki"].truncated is False
    world["rows"]["handbook"] = []
    found = await _answers([WIKI], {"wiki": detail}, rows=True)
    assert found["wiki"] is not None and found["wiki"].truncated is True
    assert found["wiki"].counts == {"excluded": 2} and found["wiki"].items == []


async def test_before_a_listing_was_recorded_an_admin_gets_null(world: dict[str, Any]) -> None:
    found = await _answers([WIKI], {"wiki": {"unread": "not a summary"}}, rows=True)
    assert found == {"wiki": None}
    assert world["reads"] == []

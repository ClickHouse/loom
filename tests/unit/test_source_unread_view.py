"""What `knowledge.source.list` and `knowledge.source.inspect` serve of a listing's unread
record: namespace admins alone see it; a platform admin sees both parts, every other admin
the shared part, byte-identical whether or not the listing noted private entries; a source
whose sync state lives in the mirror reads its mirror row, one read for all of them, which
a caller who administers none of them never causes; a failed read answers null, noted."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import mirrors, source_unread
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
DRIVE = _src("drive", "21111111-2222-4333-8444-555555555555", access=MIRRORED_ACCESS)
SHARES = _src("shares", "31111111-2222-4333-8444-555555555555", access=MIRRORED_ACCESS)


def _detail(private: Part | None = None) -> dict[str, Any]:
    summary = Summary("pass-1", "2026-12-20T08:00:00+00:00", SHARED, private or Part())
    return {"unread": summary.stored()}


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
    logged in `reads`, the mirror state read failing with `fail`. `rows` are the sampled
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
        if state["fail"]:
            raise RuntimeError("down")
        return {
            sid: {"state_value": "ok", "detail": json.dumps(d)}
            for sid, d in state["states"].items()
            if sid in sources
        }

    async def read_listing(
        org: str, namespaces: list[str], source_id: str, listing_id: str
    ) -> list[dict[str, Any]]:
        state["reads"].append(("rows", sorted(namespaces)))
        return [r for ns in namespaces for r in state["rows"].get(ns, [])]

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(source_unread.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(source_unread.source_store, "read_states", read_states)
    monkeypatch.setattr(source_unread.store, "read_listing", read_listing)
    return state


async def _answers(
    srcs: list[KnowledgeSource],
    details: dict[str, dict[str, Any]],
    *,
    admin: bool = True,
    platform_admin: bool = False,
    rows: bool = False,
) -> dict[str, Any]:
    async def administers(src: KnowledgeSource) -> bool:
        return admin

    return await source_unread.answers(
        "acme",
        "handbook",
        srcs,
        details,
        admin=administers,
        platform_admin=platform_admin,
        op=OP,
        rows=rows,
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
    world["rows"]["handbook"].append(_row("https://docs.example.com/p2", private=True))
    after = _dump(await _answers([WIKI], {"wiki": _detail(PRIVATE)}, rows=True))
    assert after == before
    out = json.loads(after["wiki"])
    assert out["counts"] == {"excluded": 2} and out["truncated"] is False
    assert [i["entry_id"] or i["address"] for i in out["items"]] == [
        "e-old",
        "https://docs.example.com/a",
    ]
    # The rows of the mirror are never read for an admin who is not a platform admin.
    assert ("rows", ["handbook"]) in world["reads"]
    assert ("rows", [MIRROR, "handbook"]) not in world["reads"]


async def test_a_platform_admin_sees_both_parts_merged_with_the_mirror_rows(
    world: dict[str, Any],
) -> None:
    world["rows"][MIRROR] = [_row("https://docs.example.com/private", private=True)]
    found = await _answers([WIKI], {"wiki": _detail(PRIVATE)}, platform_admin=True, rows=True)
    out = found["wiki"]
    assert out.counts == {"excluded": 3, "acl_stale": 4}
    assert out.truncated is True
    assert [i.entry_id for i in out.items if i.entry_id] == ["e-mirror", "e-old"]
    assert {i.address for i in out.items if i.address} == {
        "https://docs.example.com/a",
        "https://docs.example.com/private",
    }
    assert ("rows", [MIRROR, "handbook"]) in world["reads"]


async def test_a_source_whose_state_lives_in_the_mirror_reads_its_mirror_row_once_for_all(
    world: dict[str, Any],
) -> None:
    world["states"] = {DRIVE.source_id: _detail(PRIVATE), SHARES.source_id: _detail()}
    # The namespace rows of mirrored sources hold codes and times, no summary.
    found = await _answers([WIKI, DRIVE, SHARES], {"wiki": _detail()})
    assert [r for r in world["reads"] if r[0] == "states"] == [
        ("states", MIRROR, sorted([DRIVE.source_id, SHARES.source_id]))
    ]
    assert found["drive"] is not None and found["drive"].listing_id == "pass-1"
    assert found["drive"].counts == {"excluded": 2}
    assert found["wiki"] is not None and found["shares"] is not None


async def test_a_failed_mirror_read_answers_null_noted_and_leaves_other_sources(
    world: dict[str, Any],
) -> None:
    world["fail"] = True
    with degradations.scoped():
        found = await _answers([WIKI, DRIVE], {"wiki": _detail()})
        noted = degradations.current()
    assert found["drive"] is None
    assert found["wiki"] is not None
    assert noted and all("unread_failed" in n for n in noted)


async def test_before_a_listing_was_recorded_an_admin_gets_null(world: dict[str, Any]) -> None:
    found = await _answers([WIKI], {"wiki": {"unread": "not a summary"}}, rows=True)
    assert found == {"wiki": None}
    assert world["reads"] == []

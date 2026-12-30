"""memory.for_file counts the rows its head filter dropped (`stale_dropped`): rows the
read selected in ClickHouse that the memory authority no longer serves at the revision
read. The listing for other readers and the code lessons read take the kept rows and
report no count.

Each head filter reads the heads with the versions an open publication request lets in
exactly when the read it checks let them in (`current_file_rows(requested=)`):
memory.for_file serves them to their holder, and a listing or a lesson read beside a code
answer serves none."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import for_file as mff
from tests.unit.test_file_rules_shared import (
    _ME,
    _allow,
    _fan_out,
    _OwnCH,
    _request,
    _row,
    _take_up,
    _TakenCH,
    _team_rule,
)
from tests.unit.test_file_rules_shared import fixed_now as fixed_now  # the fixture

_IDENT = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1, "content_sha256": "h"}

# One head read: the namespaces of the keys it asked for, and whether it let in the versions
# an open publication request names.
Asked = tuple[frozenset[str], bool]


def _authority(monkeypatch: pytest.MonkeyPatch, later: set[str], gone: set[str]) -> list[Asked]:
    """The Postgres authority on, serving every asked key at version 1 but those in
    `later` (their head is one version on) and those in `gone` (they have no head);
    returns the head reads made."""
    asked: list[Asked] = []

    async def heads(keys: Any, *, requested: bool) -> dict[Any, dict[str, Any]]:
        asked.append((frozenset(k[1] for k in keys), requested))
        return {
            k: {
                "version": 2 if k[-1] in later else 1,
                "content_sha256": "h",
                "status": "active",
                "memory_id": f"id-{k[-1]}",
            }
            for k in keys
            if k[-1] not in gone
        }

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    return asked


@pytest.mark.asyncio
async def test_rows_behind_their_head_are_counted(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Three rows selected, one head a version on and one head gone: one hit, and the
    two dropped rows are counted. A drop that is not counted leaves 0 here."""
    rows = [_row(key, f"text of {key}", **_IDENT) for key in ("kept", "rewritten", "deleted")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    asked = _authority(monkeypatch, later={"rewritten"}, gone={"deleted"})
    out = await mff.handle_memory_for_file(_request())
    assert [h.memory_key for h in out.hits] == ["kept"]
    assert out.total == 1 and out.stale_dropped == 2
    # the request's own read lets in a requested version, and its head filter alike
    assert asked == [(frozenset({"session"}), True)]
    assert "text of rewritten" not in out.rendered and "text of deleted" not in out.rendered
    assert [p.memory_key for p in out.printed] == ["kept"]


@pytest.mark.asyncio
async def test_every_selected_row_dropped_counts_them_all(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    rows = [_row(key, "v", **_IDENT) for key in ("a", "b")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    _authority(monkeypatch, later={"a", "b"}, gone=set())
    out = await mff.handle_memory_for_file(_request())
    assert out.hits == [] and out.total == 0 and out.rendered == ""
    assert out.stale_dropped == 2


@pytest.mark.asyncio
async def test_the_count_is_zero_without_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """With ClickHouse as the only authority no head is read and nothing is dropped."""

    async def heads(keys: Any, **_: Any) -> dict[Any, dict[str, Any]]:
        raise AssertionError("no head is read with ClickHouse as the only authority")

    rows = [_row(key, "v", **_IDENT) for key in ("a", "b")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    monkeypatch.setattr(mff.pg, "enabled", lambda: False)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert sorted(h.memory_key for h in out.hits) == ["a", "b"] and out.stale_dropped == 0
    assert await mff.current_file_rows("o", rows, requested=True) == (rows, 0)
    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    assert await mff.current_file_rows("o", [], requested=True) == ([], 0)  # nothing selected


@pytest.mark.asyncio
async def test_own_namespace_drops_are_added_to_the_merged_reads(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """One row of the request's namespace and two of the caller's other namespace are
    behind their heads: the count is the sum of both reads' drops, the other
    namespace's included where `top_k` leaves its rows no place."""
    ch = _OwnCH(
        {
            "session": [_row("mine", "v", **_IDENT), _row("mine-behind", "old", **_IDENT)],
            "records": [
                _row("lesson", "v", actor=_ME, **_IDENT),
                _row("lesson-behind", "old", actor=_ME, **_IDENT),
                _row("lesson-gone", "old", actor=_ME, **_IDENT),
            ],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    asked = _authority(monkeypatch, later={"mine-behind", "lesson-behind"}, gone={"lesson-gone"})
    out = await mff.handle_memory_for_file(_request())
    assert [(h.namespace, h.memory_key) for h in out.hits] == [
        ("session", "mine"),
        ("records", "lesson"),
    ]
    assert out.stale_dropped == 3
    # the request's own read and the read of the caller's rows elsewhere (`_read_own`)
    assert set(asked) == {(frozenset({"session"}), True), (frozenset({"records"}), True)}
    # `top_k` 1 selects the request's first row alone and leaves the other namespace's
    # rows no place: its two drops are still counted
    cut = await mff.handle_memory_for_file(_request(top_k=1))
    assert [h.memory_key for h in cut.hits] == ["mine"] and cut.stale_dropped == 2
    # the wider read off: the request's own drop alone
    monkeypatch.setattr(mff.settings, "memory_search_default_namespace_scope", "this")
    assert (await mff.handle_memory_for_file(_request())).stale_dropped == 1


@pytest.mark.asyncio
async def test_drops_of_an_extra_namespace_are_counted(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """The merged read of the request's namespace and a team namespace counts the rows
    of both that are behind their heads."""
    from server.auth import authz

    ch = _OwnCH(
        {
            "session": [_row("mine", "v", **_IDENT), _row("mine-behind", "old", **_IDENT)],
            "team": [_row("rule", "v", **_IDENT), _row("rule-gone", "old", **_IDENT)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"team"}))
    asked = _authority(monkeypatch, later={"mine-behind"}, gone={"rule-gone"})
    out = await mff.handle_memory_for_file(_request(tags=[], extra_namespaces=["team"]))
    assert sorted((h.namespace, h.memory_key) for h in out.hits) == [
        ("session", "mine"),
        ("team", "rule"),
    ]
    assert out.stale_dropped == 2
    assert asked == [(frozenset({"session", "team"}), True)]


@pytest.mark.asyncio
async def test_drops_of_a_taken_up_namespace_are_counted(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """The read of the namespaces the caller took up (`_read_taken_up`) lets in a
    requested version, as the request's own read does, and its head filter reads the heads
    alike: a rule behind its head is dropped and counted."""
    ch = _TakenCH(
        {
            "session": [_row("mine", "v", **_IDENT)],
            "team-pay": [_team_rule(**_IDENT), _team_rule("rules/behind", **_IDENT)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _take_up(monkeypatch, ["team-pay"])
    asked = _authority(monkeypatch, later={"rules/behind"}, gone=set())
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    assert [(h.namespace, h.memory_key) for h in out.hits] == [
        ("session", "mine"),
        ("team-pay", "rules/no-card-data"),
    ]
    assert out.stale_dropped == 1
    assert set(asked) == {(frozenset({"session"}), True), (frozenset({"team-pay"}), True)}


@pytest.mark.asyncio
async def test_a_failed_read_of_the_other_namespaces_adds_no_drop(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    ch = _OwnCH(
        {
            "session": [_row("mine-behind", "old", **_IDENT)],
            "records": [_row("lesson", "v", actor=_ME, **_IDENT)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])

    async def heads(keys: Any, **_: Any) -> dict[Any, dict[str, Any]]:
        if any(k[1] == "records" for k in keys):
            raise RuntimeError("postgres is down")
        return {k: {"version": 2, "content_sha256": "h", "status": "active"} for k in keys}

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert out.hits == [] and out.stale_dropped == 1


@pytest.mark.asyncio
async def test_the_listing_for_other_readers_keeps_its_two_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`listing_rows` answers (rows, links skipped): its readers report no count, so a
    third value would break each of them."""
    rows = [_row(key, "v", **_IDENT) for key in ("kept", "rewritten")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    asked = _authority(monkeypatch, later={"rewritten"}, gone=set())
    listed = await mff.listing_rows(_request())
    assert len(listed) == 2
    hits, skipped = listed
    assert [h["memory_key"] for h in hits] == ["kept"] and skipped is False
    assert "stale_dropped" not in hits[0]
    # the listing is read beside a code answer: no requested version, read or checked
    assert asked == [(frozenset({"session"}), False)]


@pytest.mark.asyncio
async def test_the_lessons_read_serves_the_kept_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The code lessons answer holds the rows the authority still serves and no count."""
    from tests.unit.test_memory_code_plane_reads import _excerpt, _lessons, _link

    ident = {"agent": "a", "session_id": "-", "version": 1}
    excerpts = [_excerpt("m1", "kept") | ident, _excerpt("m2", "rewritten") | ident]
    asked: list[bool] = []

    async def heads(keys: Any, *, requested: bool) -> dict[Any, dict[str, Any]]:
        asked.append(requested)
        return {
            k: {
                "version": 2 if k[-1] == "rewritten" else 1,
                "content_sha256": b"a" * 64,
                "status": "active",
                "memory_id": "m2" if k[-1] == "rewritten" else "m1",
            }
            for k in keys
        }

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await _lessons(
        monkeypatch,
        [_link("m1"), _link("m2")],
        excerpts,
        [("src/a.py", "src.a::Reader::read", "h1")],
    )
    assert [lesson["memory_key"] for lesson in out] == ["kept"]
    assert all("stale_dropped" not in lesson for lesson in out)
    # a lesson is read beside the code (`served_excerpts`): no requested version
    assert asked == [False]

"""A recording source's links follow its switch: with links off, the turn blanks every
stored link in batches before it opens the store, and clears `stored` only on a pass
whose first read finds none; with links on, it marks `stored` in the sync state before
any link is written and adds the link to a bounded number of maps a turn. The turn-map
store is a fake keyed by (source_uri, revision); the sync state is the registry fake's."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import source_sync, source_sync_recording
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store.discussion_turns import UnlinkedKey
from tests.unit.test_knowledge_source_recordings import (  # noqa: F401
    MEETING,
    ZOOM_KEY,
    ZOOM_SCOPES,
    _source,
    _Stores,
    _zoom_recording,
    stores,
)
from tests.unit.test_knowledge_source_sync import _detail, _World, world  # noqa: F401

LINK = "https://zoom.us/rec/share/x"


class _Maps:
    """The turn maps of the source's documents: each key's link, version and instance."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, int], dict[str, Any]] = {}
        self.calls: list[Any] = []
        self.dropped: set[tuple[str, int]] = set()  # blanks the store loses

    def add(self, n: int, *, linked: bool, start: int = 0) -> None:
        for i in range(start, start + n):
            self.rows[(f"https://api.zoom.us/v2/meetings/r{i:05d}/recordings", 1)] = {
                "link": LINK if linked else "",
                "version": 10,
                "item_id": f"r{i:05d}",
            }

    def linked(self) -> int:
        return sum(1 for r in self.rows.values() if r["link"])

    async def linked_keys(self, org: str, ns: str, tag: str, *, limit: int) -> list[Any]:
        self.calls.append("linked_keys")
        keys = sorted(k for k, r in self.rows.items() if r["link"])[:limit]
        return [(u, rv, self.rows[(u, rv)]["version"]) for u, rv in keys]

    async def blank_links(self, org: str, ns: str, keys: list[Any], *, version: int) -> None:
        self.calls.append(("blank_links", len(keys)))
        for key in keys:
            assert version > self.rows[key]["version"]
            if key not in self.dropped:
                self.rows[key] = {**self.rows[key], "link": "", "version": version}

    async def linked_among(self, org: str, ns: str, keys: list[Any]) -> set[Any]:
        return {k for k in keys if self.rows[k]["link"]}

    async def unlinked_keys(
        self, org: str, ns: str, tag: str, *, after: str, limit: int
    ) -> list[UnlinkedKey]:
        self.calls.append(("unlinked_keys", after))
        keys = sorted(k for k, r in self.rows.items() if not r["link"] and k[0] > after)[:limit]
        return [
            UnlinkedKey(u, rv, self.rows[(u, rv)]["version"], self.rows[(u, rv)]["item_id"])
            for u, rv in keys
        ]

    async def set_link(
        self, org: str, ns: str, uri: str, revision: int, link: str, *, version: int
    ) -> None:
        self.calls.append(("set_link", uri))
        assert version > self.rows[(uri, revision)]["version"]
        self.rows[(uri, revision)] = {
            **self.rows[(uri, revision)],
            "link": link,
            "version": version,
        }

    async def turn_maps_many(self, org: str, keys: list[Any], **_: Any) -> dict[Any, Any]:
        return {
            (ns, u, rv): SimpleNamespace(recording_link=self.rows[(u, rv)]["link"])
            for ns, u, rv in keys
            if (u, rv) in self.rows
        }


class _Run:
    """A pass whose time budget runs out after `batches` checks."""

    def __init__(self, batches: int = 1_000) -> None:
        self.checks = batches
        self.left = 40
        self.budget = SimpleNamespace(exhausted=self._exhausted)

    def _exhausted(self) -> bool:
        self.checks -= 1
        return self.checks < 0


@pytest.fixture
def maps(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> _Maps:
    m = _Maps()
    for name in (
        "linked_keys",
        "blank_links",
        "linked_among",
        "unlinked_keys",
        "set_link",
        "turn_maps_many",
    ):
        monkeypatch.setattr(source_sync_recording.discussion_turns, name, getattr(m, name))

    @contextlib.asynccontextmanager
    async def _lease(org: str, ns: str, **_: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(source_sync_recording.source_ops, "sources_lease", _lease)
    world.sources = [_source("zoom", [MEETING], ZOOM_KEY)]
    return m


def _links(world: _World) -> dict[str, Any]:  # noqa: F811
    return _detail(world, "calls").get("links", {})


def _switch(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    """The source's controls row, with its recording links `on` or off."""

    async def _read(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        return {
            "calls": {
                "source_name": "calls",
                "source_id": "id-calls",
                "retention_days": 0,
                "retention_scope": "",
                "follow_store": 0,
                "recording_links": int(on),
                "optout_reaction": "",
                "version": 1,
            }
        }

    monkeypatch.setattr(controls_store, "read_controls", _read)


def _state(world: _World, links: dict[str, Any]) -> None:  # noqa: F811
    world.states["calls"] = {"state_value": "", "detail": json.dumps({"links": links})}


def _off(maps: _Maps, run: _Run, applied: dict[str, Any], world: _World) -> dict[str, Any]:  # noqa: F811
    src = world.sources[0]
    return asyncio.run(source_sync_recording._links_off_leg(src, run, applied))  # type: ignore[arg-type]


STORED = {"applied": True, "stored": True, "cursor": ""}


# the off leg


def test_the_off_leg_blanks_every_link_in_batches_and_clears_stored_a_pass_later(
    maps: _Maps,
    world: _World,  # noqa: F811
) -> None:
    maps.add(1_200, linked=True)
    _state(world, STORED)
    got = _off(maps, _Run(), dict(STORED), world)
    assert maps.linked() == 0
    assert [c for c in maps.calls if c != "linked_keys"] == [
        ("blank_links", 500),
        ("blank_links", 500),
        ("blank_links", 200),
    ]
    assert got == {"applied": False, "stored": True, "cursor": ""}
    # The state forgot the on walk before the first blank.
    assert _links(world) == {"applied": False, "stored": True, "cursor": ""}
    maps.calls.clear()
    got = _off(maps, _Run(), got, world)
    assert maps.calls == ["linked_keys"]
    assert got == {"applied": False, "stored": False, "cursor": ""}


def test_the_state_forgets_the_walk_before_the_first_blank_once_a_cycle(
    maps: _Maps,
    world: _World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    maps.add(30, linked=True)
    _state(world, {"applied": False, "stored": True, "cursor": "https://api.zoom.us/v2/x"})
    order: list[str] = []
    save = source_sync_recording._save_links
    blank = maps.blank_links

    async def _save(src: Any, links: dict[str, Any]) -> dict[str, Any]:
        order.append("save")
        return await save(src, links)

    async def _blank(*args: Any, **kw: Any) -> None:
        order.append("blank")
        await blank(*args, **kw)

    monkeypatch.setattr(source_sync_recording, "_save_links", _save)
    monkeypatch.setattr(source_sync_recording.discussion_turns, "blank_links", _blank)
    applied = {"applied": False, "stored": True, "cursor": "https://api.zoom.us/v2/x"}
    got = _off(maps, _Run(), applied, world)
    assert order == ["save", "blank"]
    assert got["cursor"] == "" and got["applied"] is False
    # The next off pass saves nothing: the walk is already forgotten.
    maps.add(5, linked=True, start=100)
    order.clear()
    _off(maps, _Run(), got, world)
    assert order == ["blank"]


def test_a_link_that_reads_back_stops_the_leg_and_the_next_pass_finishes(
    maps: _Maps,
    world: _World,  # noqa: F811
) -> None:
    maps.add(10, linked=True)
    stuck = next(iter(maps.rows))
    maps.dropped = {stuck}
    _state(world, STORED)
    got = _off(maps, _Run(), dict(STORED), world)
    assert got == {"applied": False, "stored": True, "cursor": ""}
    assert _links(world) == {"applied": False, "stored": True, "cursor": ""}
    assert maps.linked() == 1
    maps.dropped = set()
    got = _off(maps, _Run(), got, world)
    assert maps.linked() == 0 and got["stored"] is True


def test_a_spent_budget_leaves_stored_and_the_next_pass_goes_on(
    maps: _Maps,
    world: _World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_sync_recording, "LINK_BLANK_BATCH", 20)
    maps.add(60, linked=True)
    _state(world, STORED)
    got = _off(maps, _Run(batches=1), dict(STORED), world)
    assert maps.linked() == 40
    assert got == {"applied": False, "stored": True, "cursor": ""}
    got = _off(maps, _Run(), got, world)
    assert maps.linked() == 0


def test_the_off_leg_runs_before_the_store_is_opened_and_with_a_refused_credential(
    maps: _Maps,
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    maps.add(3, linked=True)
    _state(world, STORED)
    stores.token_status = 401
    asyncio.run(source_sync.run_sync())
    assert _detail(world, "calls")["status"] == "credential_invalid"
    assert maps.linked() == 0
    assert _links(world)["applied"] is False and _links(world)["stored"] is True


def test_with_links_off_and_none_stored_the_turn_reads_no_map(
    maps: _Maps,
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    stores.instances = []
    asyncio.run(source_sync.run_sync())
    assert maps.calls == []


# the on leg


def test_links_on_mark_stored_before_the_listing_and_walk_a_bounded_number_of_maps(
    maps: _Maps,
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _switch(monkeypatch, True)
    maps.add(25, linked=False)
    stores.recordings = {f"r{i:05d}": _zoom_recording() for i in range(25)}
    stores.instances = []
    seen: list[dict[str, Any]] = []
    listing = source_sync_recording.ZoomDiscussionSource.list_items

    async def _list(self: Any, since: Any) -> Any:
        seen.append(dict(_links(world)))
        return await listing(self, since)

    monkeypatch.setattr(source_sync_recording.ZoomDiscussionSource, "list_items", _list)
    asyncio.run(source_sync.run_sync())
    assert seen == [{"applied": False, "stored": True, "cursor": ""}]
    assert sum(1 for c in maps.calls if c[0] == "set_link") == 20
    assert maps.linked() == 20
    assert _links(world) == {
        "applied": False,
        "stored": True,
        "cursor": "https://api.zoom.us/v2/meetings/r00019/recordings",
    }
    asyncio.run(source_sync.run_sync())
    assert maps.linked() == 25
    assert _links(world) == {"applied": True, "stored": True, "cursor": ""}
    # A finished walk with stored kept writes no state at the turn's start, and reads no map.
    maps.calls.clear()
    asyncio.run(source_sync.run_sync())
    assert maps.calls == []


def test_a_rate_limit_ends_the_walk_with_the_cursor_before_it(
    maps: _Maps,
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    maps.add(5, linked=False)
    stores.recordings = {f"r{i:05d}": _zoom_recording() for i in range(5)}
    stores.recording_status = {"r00002": 429}
    session = source_sync_recording.Session("zoom", "tok", frozenset(ZOOM_SCOPES.split()))
    source = source_sync_recording.ZoomDiscussionSource(
        world.sources[0], session, recording_links=True
    )
    applied = {"applied": False, "stored": True, "cursor": ""}
    got = asyncio.run(
        source_sync_recording._links_on_leg(world.sources[0], source, applied, _Run())  # type: ignore[arg-type]
    )
    assert got == {
        "applied": False,
        "stored": True,
        "cursor": "https://api.zoom.us/v2/meetings/r00001/recordings",
    }
    assert maps.linked() == 2


def test_links_turned_on_after_an_off_pass_that_stopped_part_way_link_again_from_the_start(
    maps: _Maps,
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_sync_recording, "LINK_BLANK_BATCH", 20)
    maps.add(60, linked=True)
    _state(world, STORED)
    applied = _off(maps, _Run(batches=1), dict(STORED), world)
    assert maps.linked() == 40 and _links(world)["applied"] is False
    _switch(monkeypatch, True)
    stores.recordings = {f"r{i:05d}": _zoom_recording() for i in range(60)}
    stores.instances = []
    _state(world, applied)
    asyncio.run(source_sync.run_sync())
    assert ("unlinked_keys", "") in maps.calls
    assert maps.linked() == 60
    asyncio.run(source_sync.run_sync())
    assert _links(world)["applied"] is True


def test_a_failed_stored_mark_fails_the_turn_before_any_write(
    maps: _Maps,
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _switch(monkeypatch, True)
    stores.instances = [{"uuid": "rec1", "start_time": "2026-11-03T14:00:00Z"}]
    stores.recordings = {"rec1": _zoom_recording()}

    async def _fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("state store down")

    monkeypatch.setattr(source_sync_recording.source_ops, "_update_state", _fail)
    asyncio.run(source_sync.run_sync())
    assert world.upserts == []
    assert not any(c[0] == "set_link" for c in maps.calls)


def test_a_removed_source_s_stored_mark_is_source_gone(
    maps: _Maps,
    world: _World,  # noqa: F811
) -> None:
    src = world.sources[0]
    world.sources = []
    with pytest.raises(source_sync.SourceGone):
        asyncio.run(source_sync_recording._mark_links_stored(src, dict(STORED)))

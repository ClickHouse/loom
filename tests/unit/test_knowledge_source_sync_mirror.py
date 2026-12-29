"""A mirrored folder-store source's turn (server/knowledge/app/source_sync_mirror.py): its
files land in the namespace's mirror with the lists the store gives them, a changed list
is written without embedding again, an absent file reads `unread` before it is retired,
and the listing row lands last."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from server.clients import gdrive
from server.code.app.index.pass_budget import PassBudget
from server.core.errors import BackendUnavailableError
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    catalog_tags,
    legal_holds,
    mirrors,
    source_claims,
    source_sync,
    source_sync_mirror,
)
from server.knowledge.app import source_gdrive_items as gdrive_items
from server.knowledge.domain import access_list, failures, mining
from server.knowledge.domain.legal_holds import HeldSet, source_names_of
from server.knowledge.domain.parts import PLACEHOLDER
from server.knowledge.domain.sources import MIRRORED_ACCESS, home, mirror_uri
from server.knowledge.store import documents
from server.knowledge.store import mirrors as mirror_store
from server.settings import settings
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_source_sync import (
    ATTESTED,
    DOC1,
    DOCS,
    FOLDER,
    KEY,
    MEET_EXPORT,
    PDF,
    REV1,
    REV2,
    T0,
    _comment,
    _detail,
    _file,
    _Revoked,
    _Rolling,
    _source,
)
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

pytestmark = pytest.mark.usefixtures("draw_scope")

MIRROR = "acl-" + "a" * 24
READERS = [{"type": "user", "role": "reader", "emailAddress": "Ann@example.com"}]


def _mirrored(**kw: Any) -> Any:
    src = _source(access=MIRRORED_ACCESS, credential_enc="", **kw)
    return dataclasses.replace(src, secret_enc=seal("knowledge_sources.secret", KEY))


def _own(world: Any) -> dict[str, Any]:
    """The turn's own state, under the mirror and the source's id."""
    return _detail(world, _mirrored().source_id)


@pytest.fixture
def mirror(world: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace's mirror, the listing rows recorded and the list-only rewrites."""
    seen: dict[str, Any] = {"listings": [], "rewrites": [], "permission_reads": []}

    async def _live(org: str, namespace: str) -> str:
        return MIRROR

    async def _listing(org: str, namespace: str, source_id: str, name: str, started: Any) -> None:
        seen["listings"].append((namespace, source_id, name))

    async def _get_many(org: str, namespace: str, uris: list[str], **kw: Any) -> list[Any]:
        found = [await documents.get_one(org, namespace, uri) for uri in uris]
        return [d for d in found if d is not None]

    async def _insert_many(rows: list[Any], *, over: Any, **kw: Any) -> int:
        for row in rows:
            seen["rewrites"].append(row)
            world.docs[row["source_uri"]]["access_json"] = row["access_json"]
        return len(rows)

    async def _permissions(token: str, file_id: str, **kw: Any) -> Any:
        seen["permission_reads"].append(file_id)
        return None  # the store will not say

    monkeypatch.setattr(mirrors, "live_mirror", _live)
    monkeypatch.setattr(source_sync_mirror, "PERMISSIONS_PACE_S", 0)
    monkeypatch.setattr(mirror_store, "record_listing", _listing)
    monkeypatch.setattr(documents, "get_many_by_uris", _get_many)
    monkeypatch.setattr(documents, "insert_many", _insert_many)
    monkeypatch.setattr(gdrive, "file_permissions", _permissions)
    return seen


async def _current() -> None:
    return None


def _turn(world: Any, src: Any) -> Any:
    world.sources = [src]
    return asyncio.run(source_sync.run_sync())


def test_a_mirrored_file_lands_in_the_mirror_with_its_list(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_tags, "trunk_repo_tag", lambda src: "repo:abc")  # a trunk namespace
    src = _mirrored()
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    result = _turn(world, src)
    assert result.synced == 0 and result.changed == 0
    [(written, _)] = world.upserts
    address = source_sync.source_uri_of(world.files[0])
    assert written.namespace == MIRROR
    assert written.source_uri == mirror_uri(address, src.source_id)
    # No repository tag: a repository's document reads must never reach a mirror.
    assert written.tags == ["source-kind:design_doc", "source:decks", f"source-id:{src.source_id}"]
    stored = access_list.from_json(world.docs[written.source_uri]["access_json"])
    assert stored.emails == ("ann@example.com",)
    assert mirror["listings"] == [(MIRROR, src.source_id, src.name)]


def test_a_mirrored_meet_export_keeps_the_store_s_list_and_its_marker_turns(
    world: Any, mirror: Any
) -> None:
    """Fails when the transcript branch writes a mirrored Meet export with another list
    than the store gives it (`unread`, say) or without its time markers' turns."""
    src = _mirrored()
    world.files = [
        _file("meet1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc1", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    world.file_answers["meet1"] = httpx.Response(200, text=MEET_EXPORT)
    _turn(world, src)
    by_file = {inp.source_uri.split("/")[-2]: inp for inp, _ in world.upserts}
    meet, doc = by_file["meet1"], by_file["doc1"]
    assert meet.namespace == MIRROR and meet.metadata["ingested_format"] == "transcript"
    access = world.docs[meet.source_uri]["access_json"]
    assert access == world.docs[doc.source_uri]["access_json"]  # as the document branch writes
    assert access_list.from_json(access).emails == ("ann@example.com",)
    tm = world.turn_maps[meet.source_uri]
    assert tm.time_precision == "marker"
    assert [t.speaker for t in tm.turns] == ["Speaker A", "Speaker B"]
    assert world.turn_maps[doc.source_uri] is None


def test_a_file_listed_without_permissions_is_read_and_unread_when_the_store_will_not_say(
    world: Any, mirror: Any
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z")]
    _turn(world, _mirrored())
    assert mirror["permission_reads"] == ["doc1"]
    [(written, _)] = world.upserts
    assert world.docs[written.source_uri]["access_json"] == ""  # unread


def test_a_narrowed_list_rewrites_the_row_and_the_same_list_writes_nothing(
    world: Any, mirror: Any
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    for doc in world.docs.values():
        doc["revision"] = 4  # the stored row's revision, which its chunks record
    assert len(world.upserts) == 1
    _turn(world, _mirrored())  # same revision, same list
    assert len(world.upserts) == 1 and mirror["rewrites"] == []
    world.files[0]["permissions"] = []  # everyone removed, same revision
    _turn(world, _mirrored())
    assert len(world.upserts) == 1  # no content fetched, nothing embedded
    [row] = mirror["rewrites"]
    assert access_list.from_json(row["access_json"]) == access_list.AccessList()
    [(written, _)] = world.upserts
    assert row["content"] == written.content and row["tags"] == written.tags
    assert row["doc_id"] == "d" and row["version"] > 1 and row["superseded_at"] is None
    # The revision is what keeps the rewritten row searchable over its old chunks.
    assert row["revision"] == world.docs[row["source_uri"]]["revision"] == 4


def test_an_absent_file_reads_unread_before_it_is_retired(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    [(written, _)] = world.upserts
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 0)
    world.files = []
    world.file_answers["doc1"] = httpx.Response(404)
    audits = len(world.audits)
    result = _turn(world, _mirrored())
    assert [r["access_json"] for r in mirror["rewrites"]] == [""]
    assert result.removed == 0 and written.source_uri not in world.docs
    assert len(world.audits) == audits  # the audit log outlives an erasure: no address


def test_an_incomplete_listing_records_no_listing_row(world: Any, mirror: Any) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    world.incomplete_search = True
    _turn(world, _mirrored())
    assert len(world.upserts) == 1 and mirror["listings"] == []


def test_a_mirrored_source_mines_by_its_controls_never_its_row(world: Any, mirror: Any) -> None:
    """Fails when a mirrored source mines by the switch its row holds, which no admin chose
    for it, rather than by its controls' (`mining.switch_in_controls`), or when the switch
    fails its turn."""
    src = _mirrored(mine_decisions=True, kind_options=ATTESTED)  # attested: not rolling
    assert mining.served_mines(_source(mine_decisions=True, kind_options=ATTESTED))
    assert mining.eligible(src) and not mining.served_mines(src)
    assert mining.mines(src, json.dumps({"mine_decisions": True}))
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    result = _turn(world, src)
    assert result.errors == [] and result.failed == 0


def test_a_mirrored_rolling_copy_is_derived_again_when_it_is_due(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored rolling source keeps a copy past its window: its every-file
    listing finds the copy at the same revision, which is derived again once due, and the
    versions below the new head are purged in the mirror, judged by its `source-id` tag."""
    src = _mirrored(kind_options={})
    r = _Rolling(world, monkeypatch, source=src)
    r.own_tag = f"source-id:{src.source_id}"
    world.files = [_file("doc1", DOCS, REV1, permissions=READERS)]
    _turn(world, src)
    uri = mirror_uri(DOC1, src.source_id)
    assert world.docs[uri]["metadata"]["derived_at"] == T0.isoformat()
    assert _own(world)["rolling_since"] == T0.isoformat()
    r.at(25)
    _turn(world, src)
    assert r.revisions == {uri: 1}
    r.at(26)
    _turn(world, src)
    assert r.revisions == {uri: 2} and r.reuse == [False, False]
    assert r.purges == [{"uris": [uri], "below": {uri: 2}, "vectors": "window"}]
    assert _own(world)["rederived_total"] == 1


def test_a_mirrored_rolling_source_s_refused_token_runs_one_clock_on_its_namespace_row(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored rolling source's refused turns each start a fresh clock, which
    never reads revoked and never queues the purge its terms bound, a turn whose token
    step got no answer among them; when the purge is queued outside the sources lease,
    from a time other than the first refusal, or again on a later refused turn; or when a
    token that opens again leaves the clock running. The token step refuses before the
    turn knows its mirror, so the clock is the namespace row's, and the mirror row runs
    none."""
    r = _Revoked(world, monkeypatch, source=_mirrored(kind_options={}))
    first = r.turn_at(0)
    assert (first["status"], first["revoked_since"]) == ("credential_invalid", T0.isoformat())
    # A turn the token endpoint does not answer keeps the clock as the row holds it.
    r.unanswered = True
    assert r.turn_at(5)["revoked_since"] == T0.isoformat()
    r.unanswered = False
    revoked = r.turn_at(10)
    assert (revoked["status"], revoked["revoked_since"]) == ("credential_revoked", T0.isoformat())
    assert r.queued == [("decks", "credential_revoked", T0, True)]
    assert r.turn_at(20)["revoked_since"] == T0.isoformat()
    assert len(r.queued) == 1
    r.refusing = False
    world.files = [_file("doc1", DOCS, REV1, permissions=READERS)]
    assert r.turn_at(30).get("revoked_since", "") == ""
    assert _own(world).get("revoked_since", "") == ""
    assert len(r.queued) == 1


def test_a_hold_on_the_source_placed_during_a_mirrored_rolling_turn_keeps_the_versions_below(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored rolling turn reads the holds before its purge for the mirror, the
    namespace the purge names: a hold that names the source, in force at that read, covers
    the copy by its head's `source:` tag, so nothing is purged and the address leaves the
    queue. With the hold gone, the version derived next is purged below in the namespace
    the read before it asked."""
    src = _mirrored(kind_options={})
    r = _Rolling(world, monkeypatch, source=src)
    r.own_tag = f"source-id:{src.source_id}"
    world.files = [_file("doc1", DOCS, REV1, permissions=READERS)]
    _turn(world, src)
    uri = mirror_uri(DOC1, src.source_id)
    holds: dict[str, HeldSet] = {}  # by the namespace a read asks
    asked: list[str] = []  # the namespace of each read of the holds
    purged_in: list[str] = []  # the namespace of each purge
    turn_holds, purge = source_sync.turn_holds, source_sync.document_purge.purge_documents

    async def _held_set(org: str, ns: str) -> HeldSet:
        asked.append(ns)
        return holds.get(ns, HeldSet({}, {}))

    async def _tags_of(org: str, ns: str, uris: list[str], **kw: Any) -> dict[str, Any]:
        # The head of each copy stored in `ns`, by its `source:` tags.
        heads = {u: d for u in uris if (d := world.docs.get(u)) and d["namespace"] == ns}
        return {u: (source_names_of(d["tags"]), "") for u, d in heads.items()}

    async def _then_held(source: Any, turn: Any) -> HeldSet | None:
        held = await turn_holds(source, turn)
        holds[MIRROR] = HeldSet({src.name: (1,)}, {})  # placed once the turn has its own set
        return held

    async def _purge(org: str, ns: str, uris: Any, **kw: Any) -> Any:
        purged_in.append(ns)
        return await purge(org, ns, uris, **kw)

    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", _tags_of)
    monkeypatch.setattr(source_sync.document_purge, "purge_documents", _purge)
    monkeypatch.setattr(source_sync, "turn_holds", _then_held)
    r.at(26)
    _turn(world, src)
    assert r.revisions == {uri: 2}
    assert r.purges == [] and _own(world)["rolling_purge_below"] == {}
    monkeypatch.setattr(source_sync, "turn_holds", turn_holds)
    holds.clear()
    r.at(52)  # derived again at day 26: due again
    _turn(world, src)
    assert r.purges == [{"uris": [uri], "below": {uri: 3}, "vectors": "window"}]
    assert purged_in == [MIRROR] and set(asked) == {MIRROR}


def test_a_mirrored_strict_copy_removed_at_its_windows_end_is_not_fetched_again(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored strict source fetches again the revision whose copy the
    governance pass removed at its window's end, keeps the record of a file its complete
    listing no longer lists, or never fetches the file once it changes."""
    src = _mirrored(kind_options={"rolling_rederive": False})
    r = _Rolling(world, monkeypatch, source=src)
    r.own_tag = f"source-id:{src.source_id}"
    world.files = [_file("doc1", DOCS, REV1, permissions=READERS)]
    _turn(world, src)
    uri = mirror_uri(DOC1, src.source_id)
    del world.docs[uri]  # the governance pass removed it, and recorded its revision
    removed = {"doc1": REV1, "gone": REV1}
    world.states[src.source_id]["detail"] = json.dumps(_own(world) | {"rolling_expired": removed})
    _turn(world, src)
    assert r.revisions == {uri: 1} and uri not in world.docs
    assert _own(world)["skipped"] == 1 and _own(world)["rolling_expired"] == {"doc1": REV1}
    world.files = [_file("doc1", DOCS, REV2, permissions=READERS)]
    _turn(world, src)
    assert r.revisions == {uri: 2} and _own(world)["rolling_expired"] == {}


def test_a_mirror_never_takes_a_name_already_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    names = iter(["acl-" + "1" * 24, "acl-" + "2" * 24])
    taken = {"acl-" + "1" * 24}
    added: list[str] = []

    class _Directory:
        async def in_use(self, org: str, namespace: str, **kw: Any) -> bool:
            return namespace in taken

    async def _none(*a: Any, **kw: Any) -> dict[str, str]:
        return {}

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        added.append(mirror)

    from server.core import leases

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(leases, "holding", _holding)
    monkeypatch.setattr(mirrors, "new_mirror_name", lambda: next(names))
    monkeypatch.setattr(mirrors, "mirrors_of", _none)
    monkeypatch.setattr(mirrors, "add_mirror", _add)
    monkeypatch.setattr(mirrors, "directory", lambda: _Directory())
    assert asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current)) == (
        "acl-" + "2" * 24
    )
    assert added == ["acl-" + "2" * 24]


def _refuse_the_latch(world: Any, latch: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The latch store refuses (`unavailable`: an engine the proof distrusts) or does not
    answer (`unreadable`: a dropped connection)."""
    if latch == "unavailable":
        world.fault = "wrong_engine"
    elif latch == "unreadable":
        monkeypatch.setattr(world, "query_one", AsyncMock(side_effect=ConnectionError("peer")))


@pytest.mark.parametrize("latch", ["set", "unavailable", "unreadable"])
def test_a_mirror_is_made_only_after_the_deployment_latch_is_set(
    monkeypatch: pytest.MonkeyPatch, mirror_latch_world: Any, latch: str
) -> None:
    """From the first mirror on, an undeclared client is refused session content whatever
    the mirrored-sources setting says; a latch that cannot be set makes no mirror, and
    answers 503 with a 5 s wait, never a 500."""
    from server.core import leases

    added: list[tuple[str, bool]] = []

    class _Directory:
        async def in_use(self, org: str, namespace: str, **kw: Any) -> bool:
            return False

    async def _none(*a: Any, **kw: Any) -> dict[str, str]:
        return {}

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        added.append((mirror, mirror_latch_world.enabled))

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    monkeypatch.setattr(leases, "holding", _holding)
    monkeypatch.setattr(mirrors, "new_mirror_name", lambda: MIRROR)
    monkeypatch.setattr(mirrors, "mirrors_of", _none)
    monkeypatch.setattr(mirrors, "add_mirror", _add)
    monkeypatch.setattr(mirrors, "directory", lambda: _Directory())
    if latch != "set":
        _refuse_the_latch(mirror_latch_world, latch, monkeypatch)
        with pytest.raises(BackendUnavailableError) as refused:
            asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current))
        assert (refused.value.status_code, refused.value.extra["retry_after_s"]) == (503, 5)
        assert added == [] and not mirror_latch_world.enabled
        return
    assert asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current)) == MIRROR
    assert added == [(MIRROR, True)]


@pytest.mark.parametrize("latch", ["set", "unavailable", "unreadable"])
def test_a_live_mirror_is_written_only_once_the_deployment_latch_is_set(
    monkeypatch: pytest.MonkeyPatch, mirror_latch_world: Any, latch: str
) -> None:
    """Fails when a turn writes a live mirror whose latch is unset, as one made by a build
    that set none at its creation, or whose latch a restore took back, has, until the next
    boot; or when a latch that cannot be set answers anything but a 503."""

    async def _live(*a: Any, **kw: Any) -> dict[str, str]:
        return {MIRROR: "team"}

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    monkeypatch.setattr(mirrors, "mirrors_of", _live)
    if latch != "set":
        _refuse_the_latch(mirror_latch_world, latch, monkeypatch)
        with pytest.raises(BackendUnavailableError) as refused:
            asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current))
        assert (refused.value.status_code, refused.value.extra["retry_after_s"]) == (503, 5)
        assert not mirror_latch_world.enabled
        return
    assert not mirror_latch_world.enabled
    assert asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current)) == MIRROR
    assert mirror_latch_world.enabled


def _registry(monkeypatch: pytest.MonkeyPatch, add: Any, *, made_meanwhile: str = "") -> list[str]:
    """A namespace with no mirror, whose sources lease is held at once: `add` registers a
    new one. With `made_meanwhile`, another turn's mirror is live by the time this turn
    holds the lease. Returns the turn's reads of the live mirror, in order."""
    from server.core import leases

    reads: list[str] = []

    class _Directory:
        async def in_use(self, org: str, namespace: str, **kw: Any) -> bool:
            return False

    async def _live(org: str, namespace: str) -> str:
        reads.append(made_meanwhile if reads else "")
        return reads[-1]

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    monkeypatch.setattr(leases, "holding", _holding)
    monkeypatch.setattr(mirrors, "new_mirror_name", lambda: MIRROR)
    monkeypatch.setattr(mirrors, "live_mirror", _live)
    monkeypatch.setattr(mirrors, "add_mirror", add)
    monkeypatch.setattr(mirrors, "directory", lambda: _Directory())
    return reads


def test_a_new_mirror_is_registered_once_every_kept_absence_has_expired(
    monkeypatch: pytest.MonkeyPatch, mirror_latch_world: Any
) -> None:
    """Fails when a namespace's first mirror is registered before the keep window has
    passed since a fresh proof set the latch: another process that kept an absence from
    just before the write would admit an undeclared session-content call beside it."""
    from server.knowledge.store import mirror_latch
    from tests.unit.clock_fake import ManualClock
    from tests.unit.mirror_latch_fake import KeeperWorld

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(mirror_latch, "monotonic", clock.monotonic)
    monkeypatch.setattr(mirrors, "_sleep", clock.async_sleep)
    other = KeeperWorld()  # another process, which reads the same latch
    registered: list[tuple[float, bool]] = []

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        other.enabled = mirror_latch_world.enabled
        other.visible = dict.fromkeys(other.visible, mirror_latch_world.enabled)
        registered.append((clock.t, await mirror_latch.enabled(ch=other)))

    _registry(monkeypatch, _add)

    async def first_mirror() -> str:
        assert not await mirror_latch.enabled(ch=other)  # kept from 1000
        return await mirrors.ensure_mirror("o", "team", still_current=_current)

    assert asyncio.run(first_mirror()) == MIRROR
    assert registered == [(1000.0 + mirror_latch.KEPT_SECONDS, True)]
    assert clock.sleeps == [mirror_latch.KEPT_SECONDS]


def test_a_mirror_another_turn_made_meanwhile_is_returned_once_the_latch_is_set(
    monkeypatch: pytest.MonkeyPatch, mirror_latch_world: Any
) -> None:
    """Fails when a turn that finds, under the lease, a mirror made while it waited returns
    it without setting the latch again: a replica of the build before makes one with no
    latch, and a restore can take the latch back."""
    from server.knowledge.store import mirror_latch
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(mirror_latch, "monotonic", clock.monotonic)
    world = mirror_latch_world

    async def wait(seconds: float) -> None:
        # Meanwhile the build before makes the mirror, and the latch reads absent.
        await clock.async_sleep(seconds)
        world.enabled = False
        world.visible = dict.fromkeys(world.visible, False)

    added: list[str] = []

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        added.append(mirror)

    monkeypatch.setattr(mirrors, "_sleep", wait)
    reads = _registry(monkeypatch, _add, made_meanwhile=MIRROR)
    assert asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current)) == MIRROR
    assert reads == ["", MIRROR] and added == []
    assert world.enabled and world.counts["set"] == 2


def test_a_live_mirror_written_again_inside_the_window_writes_no_latch(
    monkeypatch: pytest.MonkeyPatch, mirror_latch_world: Any
) -> None:
    """Fails when each turn that writes a live mirror runs a proof of its own: a second turn
    within 5 seconds of the first answers from the kept `set`."""
    from server.knowledge.store import mirror_latch
    from tests.unit.clock_fake import ManualClock

    monkeypatch.setattr(mirror_latch, "monotonic", ManualClock(t=1000.0).monotonic)

    async def _live(*a: Any, **kw: Any) -> dict[str, str]:
        return {MIRROR: "team"}

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    monkeypatch.setattr(mirrors, "mirrors_of", _live)

    async def two_turns() -> tuple[str, str]:
        first = await mirrors.ensure_mirror("o", "team", still_current=_current)
        sent = list(mirror_latch_world.calls)
        second = await mirrors.ensure_mirror("o", "team", still_current=_current)
        assert mirror_latch_world.calls == sent
        return first, second

    assert asyncio.run(two_turns()) == (MIRROR, MIRROR)
    assert mirror_latch_world.counts["set"] == 1 and mirror_latch_world.enabled


def test_permissions_are_read_page_by_page_and_a_refusal_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = {
        "": {"permissions": [READERS[0]], "nextPageToken": "p2"},
        "p2": {"permissions": [{"type": "anyone", "role": "reader"}]},
    }

    def answer(request: httpx.Request) -> httpx.Response:
        if "/files/locked/" in request.url.path:
            return httpx.Response(403, json={"error": {"code": 403}})
        return httpx.Response(200, json=pages[request.url.params.get("pageToken", "")])

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    got = asyncio.run(gdrive.file_permissions("tok", "doc1", pace_s=0))
    assert got == [READERS[0], {"type": "anyone", "role": "reader"}]
    assert asyncio.run(gdrive.file_permissions("tok", "locked", pace_s=0)) is None


def test_a_new_revision_left_unwritten_still_takes_the_store_s_list(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 100)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="10", permissions=READERS)]
    _turn(world, _mirrored())
    # The owner shares it with nobody and uploads a revision past the size bound.
    world.files = [_file("pdf1", PDF, "2026-01-02T00:00:00.000Z", size="101", permissions=[])]
    _turn(world, _mirrored())
    assert len(world.upserts) == 1
    [row] = mirror["rewrites"]
    assert access_list.from_json(row["access_json"]) == access_list.AccessList()


def test_a_given_up_file_is_tried_again_once_per_full_interval(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    world.file_answers["bad1"] = httpx.Response(503)
    for _ in range(8):
        _turn(world, _mirrored())
    fetches = [r for r in world.requests if r.url.path.endswith("/bad1/export")]
    # One fetch a pass until it is given up, then none until the full interval.
    assert len(fetches) == failures.GIVE_UP_PASSES
    assert list(_own(world)["file_waits"]) == ["bad1"]
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 0)
    _turn(world, _mirrored())
    fetches = [r for r in world.requests if r.url.path.endswith("/bad1/export")]
    assert len(fetches) == failures.GIVE_UP_PASSES + 1  # one more try at the interval
    world.files = []
    _turn(world, _mirrored())
    assert "bad1" not in _own(world)["file_waits"]


def test_lists_read_before_the_pass_runs_out_are_written_and_no_listing_row_lands(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())
    out = {"of_time": False}

    async def _permissions(token: str, file_id: str, **kw: Any) -> Any:
        out["of_time"] = True
        return []  # everyone removed

    monkeypatch.setattr(gdrive, "file_permissions", _permissions)
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: out["of_time"])
    for f in world.files:
        del f["permissions"]  # a shared drive's files: read one at a time
    listings = len(mirror["listings"])
    _turn(world, _mirrored())
    [row] = mirror["rewrites"]  # the one list read before the deadline
    assert access_list.from_json(row["access_json"]) == access_list.AccessList()
    assert _own(world)["lists_cursor"] and len(world.upserts) == 2
    assert len(mirror["listings"]) == listings


def test_a_rate_limit_on_a_stored_copy_s_list_stops_the_turn_before_any_fetch(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())

    async def _limited(token: str, file_id: str, **kw: Any) -> Any:
        raise gdrive.RateLimited("rate_limited")

    monkeypatch.setattr(gdrive, "file_permissions", _limited)
    world.files = [
        _file("doc1", DOCS, "2026-01-03T00:00:00.000Z", permissions=READERS),  # new
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z"),  # stored, its list unread
    ]
    _turn(world, _mirrored())
    assert len(world.upserts) == 1 and _own(world)["status"] == "rate_limited"


def test_a_new_mirror_name_has_the_form_no_token_may_name() -> None:
    from server.core.naming import is_mirror_name, new_mirror_name

    assert is_mirror_name(new_mirror_name())


def test_a_failed_permission_read_reads_unread_and_the_turn_goes_on(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _failing(token: str, file_id: str, **kw: Any) -> Any:
        if file_id == "doc1":
            raise gdrive.VendorError("permissions of doc1: http 500", status=500)
        return READERS

    monkeypatch.setattr(gdrive, "file_permissions", _failing)
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z"),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z"),
    ]
    _turn(world, _mirrored())
    lists = {
        u.source_uri.split("/")[-2]: world.docs[u.source_uri]["access_json"]
        for u, _ in world.upserts
    }
    assert lists["doc1"] == ""
    assert access_list.from_json(lists["doc2"]).emails == ("ann@example.com",)
    # `unread` admits nobody, so the listing still vouches.
    assert len(mirror["listings"]) == 1 and _own(world)["status"] == "ok"
    # A note, not a mark: the dashboard shows a `listing:` note as a turn cut short.
    assert _own(world)["error"] == "permissions: a file's list could not be read"


def test_a_copy_without_live_chunks_still_takes_the_store_s_list(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 100)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="10", permissions=READERS)]
    _turn(world, _mirrored())
    [uri] = world.docs
    world.docs[uri]["chunks"] = False  # a write cut before its chunks
    world.files = [_file("pdf1", PDF, "2026-01-02T00:00:00.000Z", size="101", permissions=[])]
    _turn(world, _mirrored())
    assert access_list.from_json(world.docs[uri]["access_json"]) == access_list.AccessList()
    assert len(mirror["listings"]) == 2


def test_list_rewrites_go_on_past_the_pass_s_document_bound(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())
    monkeypatch.setattr(settings, "knowledge_source_mirror_documents_per_pass", 1)
    for f in world.files:  # both changed: the bound fetches one and defers the other
        f["modifiedTime"] = f["modifiedTime"].replace("2026-01-0", "2026-02-0")
        f["permissions"] = []
    result = _turn(world, _mirrored())
    assert not result.cut and len(world.upserts) == 3
    assert all(
        d["access_json"] == access_list.to_json(access_list.AccessList())
        for d in world.docs.values()
    )
    assert len(mirror["listings"]) == 2


def test_a_walk_cut_at_its_bounds_reads_unread_where_it_did_not_reach(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    [uri] = world.docs
    real = gdrive_items.list_items

    async def _cut(*a: Any, **kw: Any) -> Any:
        listing = await real(*a, **kw)
        return dataclasses.replace(listing, files=[], walk_cut="walk: depth bound reached")

    monkeypatch.setattr(gdrive_items, "list_items", _cut)
    world.file_answers["doc1"] = httpx.Response(
        200, json={"id": "doc1", "mimeType": DOCS, "parents": [FOLDER], "trashed": False}
    )
    _turn(world, _mirrored())
    # The document is kept (the store says it is there), its list unread.
    assert world.docs[uri]["access_json"] == ""
    assert len(mirror["listings"]) == 2


def test_a_rate_limit_on_a_new_file_s_permissions_writes_no_document(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _limited(token: str, file_id: str, **kw: Any) -> Any:
        raise gdrive.RateLimited("rate_limited")

    monkeypatch.setattr(gdrive, "file_permissions", _limited)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z")]
    _turn(world, _mirrored())
    assert world.upserts == [] and _own(world)["status"] == "rate_limited"
    # No stored copy's list was left unread, so the listing still vouches.
    assert len(mirror["listings"]) == 1


def test_a_file_whose_fetch_fails_leaves_the_listing_row_to_land(world: Any, mirror: Any) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("bad1", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    world.file_answers["bad1"] = httpx.Response(503)
    _turn(world, _mirrored())
    assert len(world.upserts) == 1 and _own(world)["status"] == "failed"
    assert len(mirror["listings"]) == 1


def test_a_list_is_compared_with_the_one_the_committed_head_holds(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    [uri] = world.docs
    widened = READERS + [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]

    async def _heads(
        org: str, namespace: str, uris: list[str]
    ) -> dict[str, documents.CommittedList]:
        # A widening committed and not yet published: ClickHouse still holds Ann alone.
        listed = access_list.to_json(access_list.from_drive_permissions(widened))
        return {uri: documents.CommittedList(listed, "")}

    monkeypatch.setattr(documents, "committed_lists_with_parts", _heads)
    _turn(world, _mirrored())  # the store names Ann alone again
    [row] = mirror["rewrites"]
    assert access_list.from_json(row["access_json"]).emails == ("ann@example.com",)


def test_a_moved_file_keeps_its_list_at_its_new_address_and_none_at_its_old(
    world: Any, mirror: Any
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    [(old, _)] = world.upserts
    world.files[0]["webViewLink"] = "https://docs.example.com/document/d/doc1b/edit"
    world.files[0]["modifiedTime"] = "2026-01-02T00:00:00.000Z"
    _turn(world, _mirrored())
    [moved] = world.docs
    assert old.source_uri not in world.docs and moved.endswith(
        "/doc1b/edit#" + _mirrored().source_id
    )
    assert access_list.from_json(world.docs[moved]["access_json"]).emails == ("ann@example.com",)


def test_a_namespace_s_live_mirror_is_kept_and_none_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    added: list[str] = []

    async def _live(org: str, namespace: str) -> str:
        return MIRROR

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        added.append(mirror)

    monkeypatch.setattr(mirrors, "live_mirror", _live)
    monkeypatch.setattr(mirrors, "add_mirror", _add)
    assert asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_current)) == MIRROR
    assert added == []


def test_a_source_removed_before_its_turn_makes_no_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import leases

    added: list[str] = []

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        yield True

    async def _none(org: str, namespace: str) -> str:
        return ""

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        added.append(mirror)

    async def _gone() -> None:
        raise source_sync.SourceGone("o/team/decks")  # the namespace's erasure removed it

    monkeypatch.setattr(leases, "holding", _holding)
    monkeypatch.setattr(mirrors, "live_mirror", _none)
    monkeypatch.setattr(mirrors, "add_mirror", _add)
    with pytest.raises(source_sync.SourceGone):
        asyncio.run(mirrors.ensure_mirror("o", "team", still_current=_gone))
    assert added == []


def test_a_publication_still_owed_in_the_mirror_records_no_listing_row(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _owed(org: str, namespace: str, uri_suffix: str) -> str:
        return "owed" if namespace == MIRROR else ""  # a head ClickHouse has no row for yet

    monkeypatch.setattr(documents, "publications_owed", _owed)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    assert len(world.upserts) == 1 and mirror["listings"] == []


def test_a_mirrored_source_is_not_synced_while_auth_is_off(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    result = _turn(world, _mirrored())
    assert (result.sources, world.upserts, mirror["listings"]) == (0, [], [])


def test_two_turns_at_once_make_one_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import leases

    registry: dict[str, str] = {}
    lock = asyncio.Lock()
    names = iter(["acl-" + "1" * 24, "acl-" + "2" * 24])

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        async with lock:
            yield True

    async def _mirrors_of(org: str, namespaces: list[str], **kw: Any) -> dict[str, str]:
        await asyncio.sleep(0)  # the other turn runs between the read and the write
        return {m: ns for m, ns in registry.items() if ns in namespaces}

    async def _add(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        await asyncio.sleep(0)
        registry[mirror] = namespace

    class _Directory:
        async def in_use(self, org: str, namespace: str, **kw: Any) -> bool:
            return False

    monkeypatch.setattr(leases, "holding", _holding)
    monkeypatch.setattr(mirrors, "mirrors_of", _mirrors_of)
    monkeypatch.setattr(mirrors, "add_mirror", _add)
    monkeypatch.setattr(mirrors, "new_mirror_name", lambda: next(names))
    monkeypatch.setattr(mirrors, "directory", lambda: _Directory())

    async def _both() -> list[str]:
        made = (mirrors.ensure_mirror("o", "team", still_current=_current) for _ in range(2))
        return list(await asyncio.gather(*made))

    made = asyncio.run(_both())
    assert made[0] == made[1] and len(registry) == 1


def test_a_publication_owed_when_the_copies_were_read_records_no_listing_row(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(["owed", ""])  # owed at the read, settled by the turn's end

    async def _owed(org: str, namespace: str, uri_suffix: str) -> str:
        return next(answers)

    monkeypatch.setattr(documents, "publications_owed", _owed)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    assert len(world.upserts) == 1 and mirror["listings"] == []
    assert _own(world)["error"] == "publication: a write is not in ClickHouse yet"


def test_a_failed_permission_read_does_not_hold_back_retirement(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())

    async def _failing(token: str, file_id: str, **kw: Any) -> Any:
        raise gdrive.VendorError("permissions of doc1: http 500", status=500)

    monkeypatch.setattr(gdrive, "file_permissions", _failing)
    del world.files[0]["permissions"]
    gone = world.files.pop()  # doc2 deleted in the store
    world.file_answers[gone["id"]] = httpx.Response(404)
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 0)
    result = _turn(world, _mirrored())
    assert result.removed == 0 and len(world.docs) == 1


def test_an_incomplete_search_leaves_an_unlisted_copy_s_list_as_it_was(
    world: Any, mirror: Any
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    world.files, world.incomplete_search = [], True
    _turn(world, _mirrored())
    assert mirror["rewrites"] == []


def test_lists_read_before_a_rate_limit_in_the_same_batch_are_written(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())

    async def _limited_after_one(token: str, file_id: str, **kw: Any) -> Any:
        if file_id == "doc2":
            raise gdrive.RateLimited("rate_limited")
        return []  # doc1 shared with nobody now

    monkeypatch.setattr(gdrive, "file_permissions", _limited_after_one)
    for f in world.files:
        del f["permissions"]
    _turn(world, _mirrored())
    [row] = mirror["rewrites"]
    assert row["source_uri"].split("/")[-2] == "doc1"
    assert access_list.from_json(row["access_json"]) == access_list.AccessList()
    assert _own(world)["status"] == "rate_limited"


def test_a_cut_in_a_later_batch_keeps_the_earlier_batches_writes(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file(f"doc{n}", DOCS, f"2026-01-0{n}T00:00:00.000Z", permissions=READERS)
        for n in (1, 2, 3)
    ]
    _turn(world, _mirrored())
    out = {"reads": 0}

    async def _permissions(token: str, file_id: str, **kw: Any) -> Any:
        out["reads"] += 1
        return []

    monkeypatch.setattr(source_sync_mirror, "REWRITE_BATCH", 1)
    monkeypatch.setattr(gdrive, "file_permissions", _permissions)
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: out["reads"] >= 2)
    for f in world.files:
        del f["permissions"]
    listings = len(mirror["listings"])
    _turn(world, _mirrored())
    narrowed = sorted(r["source_uri"] for r in mirror["rewrites"])
    assert _own(world)["lists_cursor"] and narrowed == sorted(world.docs)[:2]  # batches 1, 2
    assert len(mirror["listings"]) == listings


def test_past_the_deadline_a_list_the_listing_carried_is_still_written(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())
    out = {"read": False}
    real = source_sync_mirror.store.every_copy

    async def _then_out_of_time(*a: Any, **kw: Any) -> Any:
        copies = await real(*a, **kw)
        out["read"] = True
        return copies

    monkeypatch.setattr(source_sync_mirror.store, "every_copy", _then_out_of_time)
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: out["read"])
    del world.files[0]["permissions"]  # doc1's list needs a read, which the deadline stops
    world.files[1]["permissions"] = []  # doc2's, narrowed, came with the listing
    listings = len(mirror["listings"])
    _turn(world, _mirrored())
    [row] = mirror["rewrites"]
    assert row["source_uri"].split("/")[-2] == "doc2"
    assert access_list.from_json(row["access_json"]) == access_list.AccessList()
    assert _own(world)["lists_cursor"] and len(mirror["listings"]) == listings


def test_a_mirrored_source_without_a_mirror_turn_is_refused_a_turn() -> None:
    src = dataclasses.replace(_mirrored(), kind="notion")
    with pytest.raises(ValueError, match="does not sync"):
        source_sync._turn_of(src)


def test_a_rate_limit_on_a_new_file_after_the_lists_keeps_the_listing_row(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())

    async def _limited(token: str, file_id: str, **kw: Any) -> Any:
        raise gdrive.RateLimited("rate_limited")

    monkeypatch.setattr(gdrive, "file_permissions", _limited)
    world.files[0]["permissions"] = []  # the stored copy's list, narrowed
    world.files.append(_file("doc2", DOCS, "2026-01-02T00:00:00.000Z"))  # new, unlisted perms
    _turn(world, _mirrored())
    [row] = mirror["rewrites"]
    assert access_list.from_json(row["access_json"]) == access_list.AccessList()
    assert len(world.upserts) == 1 and len(mirror["listings"]) == 2


def test_no_mirror_is_made_for_a_source_that_cannot_list(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[str] = []

    async def _ensure(org: str, namespace: str, **kw: Any) -> str:
        made.append(namespace)
        return MIRROR

    monkeypatch.setattr(mirrors, "ensure_mirror", _ensure)
    world.fail_listing = 403
    _turn(world, _mirrored())
    assert made == [] and world.upserts == []


def test_files_past_the_deadline_that_need_no_read_do_not_cut_the_turn(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())
    copies_read = {"done": False}
    real = source_sync_mirror._refresh_lists

    async def _then_out_of_time(*a: Any, **kw: Any) -> bool:
        ok = await real(*a, **kw)
        copies_read["done"] = True
        return ok

    monkeypatch.setattr(source_sync_mirror, "_refresh_lists", _then_out_of_time)
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: copies_read["done"])
    result = _turn(world, _mirrored())  # both unchanged: nothing to fetch or read
    assert not result.cut and len(mirror["listings"]) == 2


def test_a_mirrored_copy_marked_for_a_fetch_is_fetched_again_at_its_revision(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a changed strip rule left without text is marked as the turn reads every
    copy (`source_sync.mark_refetch`), and written again though its revision is the
    same; unmarked, it is not fetched."""
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    _turn(world, _mirrored())
    assert len(world.upserts) == 1

    async def marked(src: Any, copies: list[dict[str, str]]) -> None:
        for c in copies:
            c["boilerplate_refetch"] = "1"

    monkeypatch.setattr(source_sync, "mark_refetch", marked)
    _turn(world, _mirrored())
    first, again = (inp.source_uri for inp, _ in world.upserts)
    assert again == first


def test_a_turn_between_full_intervals_looks_up_no_absent_file(world: Any, mirror: Any) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    world.files = []
    before = len(world.requests)
    result = _turn(world, _mirrored())
    lookups = [r for r in world.requests[before:] if r.url.path.endswith("/files/doc1")]
    assert lookups == [] and result.removed == 0
    [(written, _)] = world.upserts
    assert world.docs[written.source_uri]["access_json"] == ""  # it admits nobody meanwhile


def test_a_deadline_with_every_list_already_listed_still_records_the_listing(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file(f"doc{n}", DOCS, f"2026-01-0{n}T00:00:00.000Z", permissions=READERS)
        for n in (1, 2, 3)
    ]
    _turn(world, _mirrored())
    out = {"read": False}
    real = source_sync_mirror.store.every_copy

    async def _then_out_of_time(*a: Any, **kw: Any) -> Any:
        copies = await real(*a, **kw)
        out["read"] = True  # the deadline passes once the stored copies are read
        return copies

    monkeypatch.setattr(source_sync_mirror, "REWRITE_BATCH", 1)
    monkeypatch.setattr(source_sync_mirror.store, "every_copy", _then_out_of_time)
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: out["read"])
    for f in world.files:
        f["permissions"] = []  # every list narrowed, each carried by the listing
    result = _turn(world, _mirrored())
    assert not result.cut and len(mirror["rewrites"]) == 3 and len(mirror["listings"]) == 2


def test_a_viewer_account_s_unread_lists_are_noted(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _will_not_say(token: str, file_id: str, **kw: Any) -> Any:
        return None  # a 403: the account may not see who the file is shared with

    monkeypatch.setattr(gdrive, "file_permissions", _will_not_say)
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z"),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z"),
    ]
    _turn(world, _mirrored())
    assert all(d["access_json"] == "" for d in world.docs.values()) and len(world.docs) == 2
    assert _own(world)["error"] == "permissions: the store gave no list for a file"


def test_a_copy_behind_its_file_is_never_widened_by_the_store_s_new_list(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 100)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="10", permissions=READERS)]
    _turn(world, _mirrored())
    [uri] = world.docs
    # A paragraph is cut in a new revision past the size bound, then Bob is added.
    bob = {"type": "user", "role": "reader", "emailAddress": "bob@example.com"}
    world.files = [
        _file("pdf1", PDF, "2026-01-02T00:00:00.000Z", size="101", permissions=[*READERS, bob])
    ]
    _turn(world, _mirrored())
    assert access_list.from_json(world.docs[uri]["access_json"]).emails == ("ann@example.com",)


def test_a_behind_copy_that_read_unread_stays_unread_until_its_content_write(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 100)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="10", permissions=READERS)]
    _turn(world, _mirrored())
    [uri] = world.docs
    # A revision past the size bound whose list could not be read, then one that can.
    world.files = [_file("pdf1", PDF, "2026-01-02T00:00:00.000Z", size="101")]

    async def _failed(token: str, file_id: str, **kw: Any) -> Any:
        raise gdrive.VendorError("503")

    monkeypatch.setattr(gdrive, "file_permissions", _failed)
    _turn(world, _mirrored())
    assert world.docs[uri]["access_json"] == ""
    world.files[0]["permissions"] = READERS
    _turn(world, _mirrored())
    assert world.docs[uri]["access_json"] == ""  # narrowing only: unread admits nobody
    world.files = [_file("pdf1", PDF, "2026-01-03T00:00:00.000Z", size="10", permissions=READERS)]
    _turn(world, _mirrored())  # the content write carries the list read with it
    assert access_list.from_json(world.docs[uri]["access_json"]).emails == ("ann@example.com",)


def test_a_copy_another_writer_holds_keeps_its_list_and_no_listing_row_lands(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    held = documents.get_many_by_uris

    async def _taken(org: str, namespace: str, uris: list[str], **kw: Any) -> list[Any]:
        return [
            d.model_copy(update={"actor": "user:someone"}) for d in await held(org, namespace, uris)
        ]

    monkeypatch.setattr(documents, "get_many_by_uris", _taken)
    world.files[0]["permissions"] = []
    listings = len(mirror["listings"])
    _turn(world, _mirrored())
    assert mirror["rewrites"] == [] and len(mirror["listings"]) == listings
    assert _own(world)["error"] == "permissions: a stored copy is not this source's to write"


def test_a_copy_whose_claim_another_write_holds_keeps_its_list_for_the_next_turn(
    world: Any, mirror: Any, claims: FakeLeases
) -> None:
    """Fails when a copy whose claim another write holds is reported as not this
    source's, or a listing row lands for a list that was not written."""
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    [uri] = world.docs
    claims.busy = {source_claims.claim_name(_mirrored().org, MIRROR, uri)}
    world.files[0]["permissions"] = []
    listings = len(mirror["listings"])
    _turn(world, _mirrored())
    assert mirror["rewrites"] == [] and len(mirror["listings"]) == listings
    assert _own(world)["error"] == (
        "permissions: another write held a stored copy; its list is written next turn"
    )


def test_a_source_removed_since_its_last_write_lands_no_listing_row(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    listings = len(mirror["listings"])

    async def _gone(src: Any) -> None:
        raise source_sync.SourceGone("acme/team/decks")  # a namespace erasure ran meanwhile

    monkeypatch.setattr(source_sync, "require_current", _gone)
    _turn(world, _mirrored())  # nothing changed: the listing row is the turn's one write
    assert len(mirror["listings"]) == listings


def test_a_copy_another_writer_holds_does_not_stop_later_narrowings(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("doc2", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    _turn(world, _mirrored())
    held = documents.get_many_by_uris

    async def _first_taken(org: str, namespace: str, uris: list[str], **kw: Any) -> list[Any]:
        docs = await held(org, namespace, uris)
        return [
            d.model_copy(update={"actor": "user:someone"}) if "/doc1/" in d.source_uri else d
            for d in docs
        ]

    monkeypatch.setattr(source_sync_mirror, "REWRITE_BATCH", 1)
    monkeypatch.setattr(documents, "get_many_by_uris", _first_taken)
    for f in world.files:
        f["permissions"] = []
    listings = len(mirror["listings"])
    _turn(world, _mirrored())
    [row] = mirror["rewrites"]
    assert "/doc2/" in row["source_uri"] and len(mirror["listings"]) == listings


def test_a_parked_publication_is_noted_as_needing_an_operator(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _parked(org: str, namespace: str, uri_suffix: str) -> str:
        return "parked"

    monkeypatch.setattr(documents, "publications_owed", _parked)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    _turn(world, _mirrored())
    assert mirror["listings"] == []
    assert "parked; see the knowledge delivery backlog" in _own(world)["error"]


def test_a_delivery_owed_at_the_read_and_parked_by_the_end_is_noted_parked_first(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(["owed", "parked"])

    async def _owed(org: str, namespace: str, uri_suffix: str) -> str:
        return next(answers)

    async def _will_not_say(token: str, file_id: str, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(documents, "publications_owed", _owed)
    monkeypatch.setattr(gdrive, "file_permissions", _will_not_say)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z")]
    _turn(world, _mirrored())
    assert mirror["listings"] == []
    assert _own(world)["error"].startswith("publication: a write is parked")


def test_a_parked_publication_is_shown_beside_a_failed_fetch(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _parked(org: str, namespace: str, uri_suffix: str) -> str:
        return "parked"

    monkeypatch.setattr(documents, "publications_owed", _parked)
    world.files = [
        _file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS),
        _file("bad1", DOCS, "2026-01-02T00:00:00.000Z", permissions=READERS),
    ]
    world.file_answers["bad1"] = httpx.Response(503)
    _turn(world, _mirrored())
    error = _own(world)["error"]
    assert error.startswith("publication: a write is parked") and "503" in error


def test_a_parked_publication_stays_out_of_worker_logs(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _parked(org: str, namespace: str, uri_suffix: str) -> str:
        return "parked"

    monkeypatch.setattr(documents, "publications_owed", _parked)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", permissions=READERS)]
    with caplog.at_level("WARNING", logger="loom.knowledge.source_sync"):
        _turn(world, _mirrored())
    assert "publication: a write is parked" in _own(world)["error"]
    assert caplog.records == []


def test_home_refuses_an_access_this_build_does_not_know() -> None:
    assert home(_source()) == ("code-acme-app", "source:decks")
    with pytest.raises(ValueError, match="access"):
        home(_source(access="shared"))
    with pytest.raises(ValueError, match="mirror"):
        home(_mirrored())


def test_refresh_lists_compares_each_list_with_the_committed_head_a_batch_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list is compared with the row read rather than the committed head, a
    copy behind its item widens, a copy the rule leaves alone is read or written, or a
    batch's refusal is lost (`source_sync_mirror.refresh_lists`)."""
    ann = access_list.AccessList(emails=("ann@example.com",))
    both = access_list.AccessList(emails=("ann@example.com", "bob@example.com"))
    rows = {"a": ann, "b": ann, "c": ann, "d": ann, "e": both}
    targets = {"a": None, "b": both, "c": both, "d": access_list.UNREAD, "e": ann}
    copies = [{"source_uri": u, "access_json": access_list.to_json(acl)} for u, acl in rows.items()]
    read: list[list[str]] = []
    written: list[dict[str, access_list.AccessList]] = []

    async def _committed(org: str, namespace: str, uris: list[str]) -> dict[str, str]:
        read.append(list(uris))
        # A widening committed and not yet published: the row read still holds Ann alone.
        return {"b": access_list.to_json(both)} if "b" in uris else {}

    async def _write(src: Any, lists: dict[str, access_list.AccessList]) -> set[str]:
        written.append(dict(lists))
        return {"busy"} if "d" in lists else set()

    monkeypatch.setattr(source_sync_mirror, "LISTS_READ_BATCH", 2)
    monkeypatch.setattr(documents, "committed_lists", _committed)
    monkeypatch.setattr(source_sync_mirror, "write_lists", _write)
    src = dataclasses.replace(_mirrored(), mirror="acl-" + "c" * 24)
    unwritten = asyncio.run(
        source_sync_mirror.refresh_lists(
            src, copies, lambda c: targets[c["source_uri"]], lambda c: c["source_uri"] == "c"
        )
    )
    assert read == [["b", "c"], ["d", "e"]]
    assert written == [{"d": access_list.UNREAD, "e": ann}]
    assert unwritten == {"busy"}


# ---- comments, a part with its own readers ------------------------------------------------

COMMENTERS = [
    {"type": "user", "role": "writer", "emailAddress": "ann@example.com"},
    {"type": "user", "role": "commenter", "emailAddress": "bob@example.com"},
]
VIEWER = {"type": "user", "role": "reader", "emailAddress": "vic@example.com"}


def _with_comments(world: Any, permissions: list[dict[str, Any]]) -> Any:
    """A mirrored source that takes comments, after the turn that wrote its one file,
    shared as `permissions`, with one comment."""
    src = _mirrored(
        config={"folder_ids": [FOLDER], "include": ["docs"]},
        kind_options={**ATTESTED, "include_comments": True},
    )
    world.files = [_file("doc1", DOCS, REV1, permissions=permissions)]
    world.comments["doc1"] = [_comment("Ann Lee", REV1, "Ship it after the review.")]
    _turn(world, src)
    for doc in world.docs.values():
        doc["revision"] = 4  # the stored row's revision, which its chunks record
    return src


def _stored_list(world: Any) -> access_list.AccessList:
    [doc] = world.docs.values()
    return access_list.from_json(doc["access_json"])


def test_a_mirrored_copy_keeps_comments_every_reader_of_the_file_may_read(
    world: Any, mirror: Any
) -> None:
    _with_comments(world, COMMENTERS)
    [(written, _)] = world.upserts
    assert "Ship it after the review." in written.content
    assert PLACEHOLDER not in written.content
    [doc] = world.docs.values()
    assert doc["metadata"]["source_parts_inline"] == "comments"
    assert _own(world)["parts_left_out"] == 0


def test_a_mirrored_copy_leaves_out_comments_a_viewer_may_not_read(world: Any, mirror: Any) -> None:
    """Fails when a viewer, whom Drive shows no comment, reads one in the copy, or the
    copy keeps any of the comments' text."""
    _with_comments(world, [*COMMENTERS, VIEWER])
    [(written, _)] = world.upserts
    assert "Ship it" not in written.content
    assert written.content.endswith(f"\n\n{PLACEHOLDER}\n")
    assert _stored_list(world).emails == ("ann@example.com", "bob@example.com", "vic@example.com")
    [doc] = world.docs.values()
    assert "source_parts_inline" not in doc["metadata"]
    detail = _own(world)
    assert (detail["parts_left_out"], detail["comments_cut"]) == (1, 0)


@pytest.mark.parametrize("change", ["viewer-added", "commenter-made-viewer"])
def test_a_copy_keeping_its_comments_is_narrowed_and_fetched_again(
    world: Any, mirror: Any, change: str
) -> None:
    """Fails when a list refresh lets a reader who may not read a file's comments read the
    copy that holds them, a demotion that leaves the file's own list as it was included,
    or the copy waits for its file's next change to be read by its viewers again."""
    src = _with_comments(world, COMMENTERS)
    if change == "viewer-added":
        world.files[0]["permissions"] = [*COMMENTERS, VIEWER]
        readers = ("ann@example.com", "bob@example.com", "vic@example.com")
        # Who reads both the file and its comments already read the copy.
        narrowed: list[tuple[str, ...]] = []
    else:
        world.files[0]["permissions"] = [COMMENTERS[0], {**COMMENTERS[1], "role": "reader"}]
        readers = ("ann@example.com", "bob@example.com")
        narrowed = [("ann@example.com",)]
    _turn(world, src)
    # The list refresh first takes only who reads both the file and its comments.
    assert [access_list.from_json(r["access_json"]).emails for r in mirror["rewrites"]] == (
        narrowed
    )
    # Then the same turn fetches the file again and writes it for its new lists.
    first, again = (inp for inp, _ in world.upserts)
    assert again.source_uri == first.source_uri
    assert "Ship it" not in again.content and PLACEHOLDER in again.content
    assert _stored_list(world).emails == readers
    [doc] = world.docs.values()
    assert "source_parts_inline" not in doc["metadata"]


def test_a_copy_without_its_comments_takes_a_wider_list_with_no_fetch(
    world: Any, mirror: Any
) -> None:
    """Fails when a copy that holds no comment is kept from a reader the file's list now
    admits, or fetched again for it."""
    src = _with_comments(world, [*COMMENTERS, VIEWER])
    other = {"type": "user", "role": "reader", "emailAddress": "dee@example.com"}
    world.files[0]["permissions"] = [*COMMENTERS, VIEWER, other]
    _turn(world, src)
    assert len(world.upserts) == 1
    [row] = mirror["rewrites"]
    assert "dee@example.com" in access_list.from_json(row["access_json"]).emails


def _head_holding(
    monkeypatch: pytest.MonkeyPatch, uri: str, listed: list[dict[str, Any]], parts_inline: str
) -> None:
    """The copy at `uri` as the storage authority holds its newest commit, which ClickHouse
    has not published: the list `listed` gives, and the parts its text holds."""
    head = documents.CommittedList(
        access_list.to_json(access_list.from_drive_permissions(listed)), parts_inline
    )

    async def _committed(
        org: str, namespace: str, uris: list[str]
    ) -> dict[str, documents.CommittedList]:
        return {uri: head} if uri in uris else {}

    monkeypatch.setattr(documents, "committed_lists_with_parts", _committed)


def test_a_copy_whose_newest_commit_holds_comments_is_narrowed_whatever_the_option(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refresh decides from ClickHouse's older row, which holds no comment,
    or from the source's option, and writes a viewer onto an unpublished commit that keeps
    the comments."""
    src = _with_comments(world, [*COMMENTERS, VIEWER])
    [uri] = world.docs
    _head_holding(monkeypatch, uri, COMMENTERS, "comments")
    src = dataclasses.replace(src, kind_options=ATTESTED)  # comments turned off since
    _turn(world, src)
    # The commit already holds who reads both the file and its comments: no viewer is
    # written onto it, and the file is fetched again for its new lists.
    assert mirror["rewrites"] == []
    first, again = (inp for inp, _ in world.upserts)
    assert again.source_uri == first.source_uri
    assert "Ship it" not in again.content and PLACEHOLDER not in again.content


def test_a_copy_whose_newest_commit_holds_no_comment_is_widened_with_no_fetch(
    world: Any, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refresh keeps a viewer from a commit that holds no comment because
    ClickHouse's older row kept them, or fetches the file again for it."""
    src = _with_comments(world, COMMENTERS)
    [uri] = world.docs
    _head_holding(monkeypatch, uri, COMMENTERS, "")
    world.files[0]["permissions"] = [*COMMENTERS, VIEWER]
    _turn(world, src)
    [row] = mirror["rewrites"]
    assert "vic@example.com" in access_list.from_json(row["access_json"]).emails
    assert len(world.upserts) == 1


def test_a_committed_list_reads_the_parts_its_head_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the parts a head holds are not read with its list, or a head whose
    metadata names none, or is not a JSON object, reads as holding some."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    heads = {
        "a": ("[]", '{"source_parts_inline": "comments"}'),
        "b": ("[]", "{}"),
        "c": ("[]", '{"source_parts_inline": ["comments"]}'),
        "d": ("[]", "not json"),
    }

    async def _heads(org: str, namespace: str, uris: Any) -> dict[str, tuple[str, str]]:
        return heads

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "head_lists_with_metadata", _heads)
    got = asyncio.run(documents.committed_lists_with_parts("acme", "docs", list(heads)))
    assert got == {
        "a": documents.CommittedList("[]", "comments"),
        "b": documents.CommittedList("[]", ""),
        "c": documents.CommittedList("[]", ""),
        "d": documents.CommittedList("[]", ""),
    }


def test_the_head_read_ships_metadata_only_where_it_may_name_the_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list read ships every head's metadata, though few name the parts
    their text holds, or reads a head whose metadata it left out as anything but none."""
    from server.core import pg
    from server.knowledge.domain.source_fields import PARTS_INLINE_KEY
    from server.knowledge.store import pg_documents

    asked: list[tuple[str, tuple[Any, ...]]] = []
    commented = '{"source_parts_inline": "comments"}'

    async def _fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked.append((sql, args))
        return [
            {"source_uri": "a", "access_json": "[]", "metadata": commented},
            {"source_uri": "b", "access_json": "[]", "metadata": None},
        ]

    monkeypatch.setattr(pg, "fetch", _fetch)
    got = asyncio.run(pg_documents.head_lists_with_metadata("acme", "docs", ["a", "b"]))
    assert got == {"a": ("[]", commented), "b": ("[]", "")}
    [(sql, args)] = asked
    assert "strpos(row->>'metadata', $4) > 0" in sql and args[3] == PARTS_INLINE_KEY


def test_comments_a_viewer_may_not_read_are_counted_from_their_first_page(
    world: Any, mirror: Any
) -> None:
    """Fails when a section that is cut whole is read past its first page, spending the
    store's quota on comments no copy holds."""
    many = [_comment("Ann Lee", REV1, f"Plan note {n}.") for n in range(150)]

    def _pages(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("pageToken") or 0)
        more = {"nextPageToken": str(start + 100)} if start + 100 < len(many) else {}
        return httpx.Response(200, json={"comments": many[start : start + 100], **more})

    src = _mirrored(
        config={"folder_ids": [FOLDER], "include": ["docs"]},
        kind_options={**ATTESTED, "include_comments": True},
    )
    world.files = [_file("doc1", DOCS, REV1, permissions=[*COMMENTERS, VIEWER])]
    world.comments["doc1"] = _pages
    _turn(world, src)
    [read] = [r for r in world.requests if r.url.path.endswith("/comments")]
    assert read.url.params["pageSize"] == "1"
    [(written, _)] = world.upserts
    assert "Plan note" not in written.content
    assert written.content.endswith(f"\n\n{PLACEHOLDER}\n")
    assert (_own(world)["parts_left_out"], _own(world)["comments_cut"]) == (1, 0)


def test_a_file_without_comments_leaves_no_placeholder_for_a_viewer(
    world: Any, mirror: Any
) -> None:
    """Fails when a file with no comment to cut gains a placeholder or counts as one whose
    comments were left out."""
    src = _mirrored(
        config={"folder_ids": [FOLDER], "include": ["docs"]},
        kind_options={**ATTESTED, "include_comments": True},
    )
    world.files = [_file("doc1", DOCS, REV1, permissions=[*COMMENTERS, VIEWER])]
    _turn(world, src)
    [(written, _)] = world.upserts
    assert PLACEHOLDER not in written.content
    assert _own(world)["parts_left_out"] == 0

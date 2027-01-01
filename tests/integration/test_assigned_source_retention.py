"""Retention and the first-run window of a source assigned to a worker subject, against a
real ClickHouse and a running server. A deleting change on a generic, mapped, table, push
and feed source is previewed, confirmed by the source's name and pending for its hour,
and the governance pass then removes each copy past retention by item time for good,
with the mechanism `retention`, defers one a legal hold keeps, and keeps the rest. The
link, facet and mention rows of a removed copy go through the removal funnel every
source shares (`tests/integration/test_document_purge.py`). A worker skips the listed documents
before the window that hold no copy, a put of one is answered `unchanged`, and a window
of 0 and none read back through list, inspect and `loom sources show`. A copy the worker
reports gone past retention is removed by retention. Another namespace's admin learns
nothing of the source and a viewer is refused.

The copies are uploaded through the worker turn ops and the governance pass runs
in-process (`knowledge_source_governance`'s `run_pass`). The window's case runs the
worker package's `run_once` over a scripted reader, as `test_assigned_source_turn.py`
does; a source's retention while a release-behind replica serves is the mixed-version
gate's (`scripts/gates/mixed_version.py`)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

import pytest
from loom_source_worker.host_backend import READER
from loom_source_worker.mapping import digest, load
from loom_source_worker.sync_types import Listed, Page, SyncDocument

from server.knowledge.domain.assigned_source import PUSH_PROFILE_DIGEST
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._sources import assign_acknowledged
from tests.integration.test_assigned_source_turn import (
    _MAPPING,
    NAME,
    _assigned,
    _copy,
    _live_copies,
    _PermissionedBackend,
)
from tests.integration.test_legal_hold_deferral import _seed_hold
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    WORKER,
    _assign_notes,
    _post,
    _upload,
)

OP = "knowledge.source.set_retention"
RETENTION = 365
# The days before now each class's documents last changed: one past retention, one
# inside it, and one with no time, which never expires.
OLD, RECENT = 400, 10
# Each class of assigned source, by its name in the home: what its assignment sends in
# place of `_assign_notes`'s, whose generic reader's source is `notes`. The feed's is a
# table source over a feed's documents view.
CLASSES: dict[str, dict[str, Any]] = {
    "notes": {},
    "manual": {"reader": READER, "selection": "listed", "items": [{"id": "scope-0001"}]},
    "records": {"reader": "table", "selection": "listed", "items": [{"id": "records"}]},
    "rota": {
        "reader": "push",
        "profile_digest": PUSH_PROFILE_DIGEST,
        "selection": "listed",
        "items": [{"id": "*"}],
    },
    "feed": {
        "reader": "table",
        "ref": "feed-documents",
        "selection": "listed",
        "items": [{"id": "documents"}],
    },
}


def _ago(days: float | None) -> str:
    """An item time `days` before now, '' for none."""
    return "" if days is None else (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _assign(base: str, host: str, org: str, name: str) -> None:
    """The source `name` of the home, assigned to the worker subject as its class says."""
    body = {
        "org": org,
        "namespace": HOME,
        "name": name,
        "worker_subject": WORKER,
        "upstream_rights": "none",
        "reader": "pages",
        "ref": f"{name}-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
        **CLASSES[name],
    }
    made = assign_acknowledged(base, host, body)
    assert made.status_code == 200, made.text[:300]


def _claim(base: str, worker: str, org: str, name: str, reader: str = "", profile: str = "") -> str:
    """A turn of the source `name`, asked for and claimed by name: its claim."""
    fields = CLASSES.get(name, {})
    at = {"org": org, "namespace": HOME, "name": name}
    asked = _post(base, worker, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    poll = {
        **at,
        "readers": [reader or fields.get("reader", "pages")],
        "profile_digests": [profile or fields.get("profile_digest", DIGEST)],
    }
    claimed = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert claimed.status_code == 200, claimed.text[:300]
    assert claimed.json()["status"] == "claimed", claimed.text[:300]
    return str(claimed.json()["claim"])


def _put(
    base: str,
    worker: str,
    org: str,
    name: str,
    claim: str,
    document_id: str,
    days: float | None,
    **fields: Any,
) -> dict[str, Any]:
    """A put of `document_id`, last changed `days` before now: its answer."""
    text = fields.pop("text", f"# {document_id}\n\nThe {name} lamp of {document_id} is trimmed.")
    body = {
        "org": org,
        "namespace": HOME,
        "name": name,
        "claim": claim,
        **_upload(document_id, text, modified_at=_ago(days), **fields),
    }
    put = _post(base, worker, "knowledge.source.worker.put", body)
    assert put.status_code == 200, put.text[:300]
    return dict(put.json())


def _commit(
    base: str, worker: str, org: str, name: str, claim: str, gone: tuple[str, ...] = ()
) -> None:
    """The turn's last commit, reporting the documents `gone` names gone upstream."""
    body = {
        "org": org,
        "namespace": HOME,
        "name": name,
        "claim": claim,
        "seq": 1,
        "done": True,
        "listing": "complete",
        "observations": [{"document_id": d, "kind": "gone"} for d in gone],
    }
    done = _post(base, worker, "knowledge.source.worker.commit", body)
    assert done.status_code == 200, done.text[:300]


def _live(base: str, token: str, org: str, uri: str) -> bool:
    got = _post(base, token, "knowledge.get", {"org": org, "namespace": HOME, "source_uri": uri})
    assert got.status_code == 200, got.text[:300]
    body = got.json()
    return bool(body.get("found")) and not body.get("superseded")


async def _removals(org: str, *states: str) -> dict[str, tuple[str, str]]:
    """The cause and mechanism of each removal record of the home in `states`, by its
    address; removed copies purged or not yet by default: the server's purge pass may
    have run."""
    from server.knowledge.app import document_removals

    found: dict[str, tuple[str, str]] = {}
    for state in states or ("removed", "purged"):
        for r in await document_removals.removals_where(org, HOME, state=state, limit=50):
            found[r.source_uri] = (r.cause, r.mechanism)
    return found


def _due_now(ch_client: Any, org: str, name: str, change_id: str) -> None:
    """The change's hour has passed: a newer version of its row, due a minute ago."""
    rows = ch_client.query(
        "SELECT * FROM loom.knowledge_source_changes FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_name = {name:String} "
        "AND change_id = {id:String}",
        parameters={"org": org, "ns": HOME, "name": name, "id": change_id},
    )
    row = dict(zip(rows.column_names, rows.result_rows[0], strict=True))
    row["deletes_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    row["version"] = int(row["version"]) + 1
    ch_client.insert("loom.knowledge_source_changes", [list(row.values())], column_names=list(row))


@pytest.mark.asyncio
async def test_each_class_of_assigned_source_takes_retention_by_item_time(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a deleting change on an assigned source of any class is not previewed
    with its count, is opened without the source's name or applies before its hour, or
    when the pass then keeps a copy past retention by item time, removes one inside it,
    one with no item time or one a legal hold keeps, records no deferral for the held
    one, or records a removal under another cause or mechanism."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.workers import source_governance as governance

    base = control_plane_url
    org = worker_source_org(unique_org("assigned-ret"))
    _assign_notes(base, mint_test_token, ch_client, org, WORKER, HOME)
    host = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    old: dict[str, str] = {}
    kept: dict[str, list[str]] = {}
    held: dict[str, str] = {}
    for name in CLASSES:
        if name != "notes":
            _assign(base, host, org, name)
        claim = _claim(base, worker, org, name)
        puts = [
            _put(base, worker, org, name, claim, document_id, days)
            for document_id, days in (
                ("page-1", OLD),
                ("page-2", RECENT),
                ("page-3", None),
                ("page-4", OLD),
            )
        ]
        assert [p["status"] for p in puts] == ["stored"] * 4, name
        old[name], held[name] = puts[0]["source_uri"], puts[3]["source_uri"]
        kept[name] = [p["source_uri"] for p in puts[1:3]]
        _commit(base, worker, org, name, claim)
    # A legal hold keeps each class's second copy past retention.
    _seed_hold(ch_client, org, HOME, 1, *(("document", uri) for uri in held.values()))

    async def change_retention(body: dict[str, Any]) -> Any:
        return await past_rate_limit(lambda: asyncio.to_thread(_post, base, host, OP, body))

    changes: dict[str, str] = {}
    for name in CLASSES:
        at = {"org": org, "namespace": HOME, "name": name}
        preview = await change_retention({**at, "retention_days": RETENTION, "dry_run": True})
        assert preview.status_code == 200, preview.text[:300]
        would = preview.json()["would_delete"]
        counts = (would["documents"], would["unknown_time"], would["documents_on_hold"])
        assert counts == (1, 1, 1), name
        unnamed = await change_retention({**at, "retention_days": RETENTION})
        assert unnamed.status_code == 422, unnamed.text[:300]
        assert unnamed.json()["detail"]["code"] == "CONFIRM_REQUIRED", name
        confirm = {"confirm": name, "preview_sha256": would["preview_sha256"]}
        opened = await change_retention({**at, "retention_days": RETENTION, **confirm})
        assert opened.status_code == 200, opened.text[:300]
        change = opened.json()["pending_change"]
        assert (change["documents"], opened.json()["retention_days"]) == (1, 0), name
        changes[name] = change["id"]

    await get_client().connect()
    await governance.run_pass()  # every change waits its hour
    assert all(_live(base, host, org, uri) for uri in old.values())
    for name, change_id in changes.items():
        _due_now(ch_client, org, name, change_id)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and any(_live(base, host, org, u) for u in old.values()):
        await governance.run_pass()
    for name in CLASSES:
        assert not _live(base, host, org, old[name]), name
        assert all(_live(base, host, org, uri) for uri in [*kept[name], held[name]]), name
        at = {"org": org, "namespace": HOME, "name": name}
        shown = _post(base, host, "knowledge.source.inspect", at).json()
        assert (shown["retention_days"], shown["pending_changes"]) == (RETENTION, []), name
    assert await _removals(org) == dict.fromkeys(old.values(), ("retention", "retention"))
    deferred = await _removals(org, "deferred")
    assert deferred == dict.fromkeys(held.values(), ("retention", "retention"))


class _Dated:
    """A reader that lists each document of `AGES`, last changed that many days before
    now (None: no time), and fetches any of them; `fetched` names what it fetched."""

    budgeted = True
    absence_retires = True
    AGES: dict[str, float | None] = {
        "fresh": 10,
        "edge": 700,
        "old": 1100,
        "ancient": 1800,
        "undated": None,
    }

    def __init__(self) -> None:
        self.fetched: list[str] = []

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        items = [Listed(key, "r1", _ago(days), key.title(), "") for key, days in self.AGES.items()]
        yield Page(items, [], "end", True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        self.fetched.append(document_id)
        return SyncDocument(
            id=document_id,
            title=f"{document_id.title()} notes",
            text=f"# {document_id.title()} notes\n\nThe {document_id} lamp is trimmed at dusk.",
            link="",
            revision="r1",
            modified_at=_ago(self.AGES[document_id]),
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"


def _window(base: str, admin: str, org: str, **sent: Any) -> Any:
    """The source's first-run window set as `sent` says: the answer."""
    at = {"org": org, "namespace": HOME, "name": NAME}
    out = _post(base, admin, OP, {**at, **sent})
    assert out.status_code == 200 and out.json()["changed"], out.text[:300]
    return out.json()["backfill_days"]


def _read_back(base: str, admin: str, org: str) -> tuple[Any, Any]:
    """The window list and inspect answer for the source."""
    listed = _post(base, admin, "knowledge.source.list", {"org": org, "namespace": HOME})
    (entry,) = [s for s in listed.json()["sources"] if s["name"] == NAME]
    at = {"org": org, "namespace": HOME, "name": NAME}
    shown = _post(base, admin, "knowledge.source.inspect", at).json()
    return entry.get("backfill_days"), shown.get("backfill_days")


async def _shown(base: str, admin: str, org: str, monkeypatch: Any, tmp: Path, capsys: Any) -> str:
    """What `loom sources show` prints of the source to its admin."""
    from loom import cli

    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setenv("LOOM_API_KEY", admin)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp / "token")
    capsys.readouterr()
    argv = ["sources", "show", "--server", base, "--org", org, "--namespace", HOME, "--name", NAME]
    assert await asyncio.to_thread(cli.main, argv, "loom") == 0
    return str(capsys.readouterr().out)


@pytest.mark.asyncio
async def test_the_window_keeps_out_what_no_copy_holds_and_reads_back(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    """Fails when a worker fetches a listed document before the window that holds no
    copy, or skips one inside it or with no time; when a put of one before the window
    is stored, or a changed copy before it is not; when a window of 0 stores an item
    from before the source was added; when a source with no window keeps an old item
    out; or when list, inspect and `loom sources show` do not read back 0 and none."""
    base = control_plane_url
    reader = _Dated()
    monkeypatch.setattr(
        "loom_source_worker.host.HostBackend", partial(_PermissionedBackend, reader)
    )
    org, admin, source_id, host = _assigned(
        base, mint_test_token, ch_client, worker_source_org, tmp_path, "assigned-window"
    )
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    profile = digest(load(_MAPPING))

    def turn() -> str:
        return _claim(base, worker, org, NAME, READER, profile)

    def put(claim: str, document_id: str, days: float | None, **fields: Any) -> str:
        return str(_put(base, worker, org, NAME, claim, document_id, days, **fields)["status"])

    assert _window(base, admin, org, backfill_days=730) == 730
    (run,) = (await host.run()).turns
    assert (run.outcome, run.listing, run.kept_out) == ("done", "complete", 2)
    assert sorted(reader.fetched) == ["edge", "fresh", "undated"]
    stored = sorted(uri for _, uri, _ in _live_copies(ch_client, org))
    assert stored == sorted(_copy(source_id, d) for d in ("edge", "fresh", "undated"))

    # A put the worker's filter did not stop is kept out by the server.
    claim = turn()
    assert put(claim, "ancient", 1800) == "unchanged"
    _commit(base, worker, org, NAME, claim)

    assert _window(base, admin, org, backfill_days=0) == 0
    assert _read_back(base, admin, org) == (0, 0)
    shown = await _shown(base, admin, org, monkeypatch, tmp_path, capsys)
    assert "First run reads only items from after the source was added." in shown
    claim = turn()
    assert put(claim, "yesterday", 1) == "unchanged"
    changed = {"text": "# Fresh notes\n\nThe lamp is trimmed at dawn.", "revision": "r2"}
    assert put(claim, "fresh", 10, **changed) == "stored"
    assert put(claim, "today", 0) == "stored"
    _commit(base, worker, org, NAME, claim)

    assert _window(base, admin, org, backfill_all=True) is None
    assert _read_back(base, admin, org) == (None, None)
    shown = await _shown(base, admin, org, monkeypatch, tmp_path, capsys)
    assert "First run reads every item." in shown
    claim = turn()
    assert put(claim, "ancient", 1800) == "stored"
    _commit(base, worker, org, NAME, claim)


@pytest.mark.asyncio
async def test_a_copy_reported_gone_past_retention_is_removed_by_retention(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy the worker reports gone whose item time is past the retention in
    force retires as reported, which keeps it restorable, or when a copy inside it is
    removed by retention."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.domain.source_controls import Controls
    from server.knowledge.store import source_controls as controls_store
    from server.knowledge.store import sources as sources_store

    base = control_plane_url
    org = worker_source_org(unique_org("assigned-gone"))
    _assign_notes(base, mint_test_token, ch_client, org, WORKER, HOME)
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    claim = _claim(base, worker, org, "notes")
    old = _put(base, worker, org, "notes", claim, "page-1", OLD)["source_uri"]
    recent = _put(base, worker, org, "notes", claim, "page-2", RECENT)["source_uri"]
    _commit(base, worker, org, "notes", claim)

    # Retention in force while the copy past it is still stored, as between two passes.
    await get_client().connect()
    src = await sources_store.get_source(org, HOME, "notes")
    assert src is not None
    version = await controls_store.controls_next_version(org, HOME, "notes")
    controls = Controls(src.source_id, RETENTION, "all")
    await controls_store.insert_controls(
        [controls_store.controls_row(src, controls, "", actor=HOST, version=version)]
    )
    claim = _claim(base, worker, org, "notes")
    _commit(base, worker, org, "notes", claim, gone=("page-1", "page-2"))

    async def both() -> dict[str, tuple[str, str]]:
        found = await _removals(org)
        return found if {old, recent} <= set(found) else {}

    found = await eventually(both, description="both reported copies removed")
    assert found[old] == ("retention", "retention")
    assert found[recent][1] != "retention"


def test_another_namespaces_admin_learns_nothing_and_a_viewer_is_refused(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an admin of another namespace or org changes an assigned source's
    retention or window, or is answered anything but the gate's refusal, which comes
    before the source is read and so tells nothing of it, or a viewer of its namespace
    changes either."""
    base = control_plane_url
    org = worker_source_org(unique_org("assigned-scope"))
    _assign_notes(base, mint_test_token, ch_client, org, WORKER, HOME)
    at = {"org": org, "namespace": HOME, "name": "notes"}
    others = (
        mint_test_token(org=org, namespaces=["fleet-other"], roles=["admin"], subject="ola"),
        mint_test_token(org=unique_org("assigned-other"), namespaces=[HOME], roles=["admin"]),
    )
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    for caller in (*others, viewer):
        refused = _post(base, caller, OP, {**at, "retention_days": 30, "backfill_days": 0})
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    host = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    shown = _post(base, host, "knowledge.source.inspect", at).json()
    assert (shown["retention_days"], shown.get("backfill_days")) == (0, None)

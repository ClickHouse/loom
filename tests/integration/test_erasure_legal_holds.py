"""Erasures under legal hold against a running server, under either memory authority (CI
runs the file in the ClickHouse parts and in `integration-postgres`): a hold placed
through `knowledge.legal_hold.place` keeps its documents out of a namespace's and a
user's erasure, which completes, reports the documents it skipped and passes its census;
releasing the hold lets the release leg finish the erasure, after which nothing of the
documents is left and the census passes again. A user's name on a held document someone
else wrote stays until the release, as the document does, and the document moves to
another namespace only once the release leg ran for it. A hold this build cannot read
refuses the erasure with nothing recorded, and a held namespace refuses its removal.
Under the Postgres authority an upload record the user writes while their catalog step
runs stays, and the census counts it unless a held document names its original. A
namespace's hold keeps its labelled document, stored in its derived shadow, from another
namespace's erasure until the hold is released.
Who reads the hold fields is the cross-principal leakage suite's case: these parts run
with auth off.

The release leg runs in this process (`hold_waits.run_released`), on this test's
namespace only, so another test's waits are left alone. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg, set_ids
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.naming import shadow_of
from server.erasure.domain import count_readers
from tests.integration import _erasure_counts as erasure_counts
from tests.integration._eventually import wait_until
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration.test_label_lapse_reads import _skip_under_postgres

pytestmark = pytest.mark.usefixtures("ch_target_required")

# Reads an org's upload records, (user id, namespace, sha256), from the store that keeps
# them under the run's memory authority.
_Records = Callable[[str], Awaitable[list[tuple[str, str, str]]]]

COLUMNS = [
    "org",
    "namespace",
    "hold_no",
    "state",
    "reason",
    "targets",
    "placed_by",
    "placed_at",
    "updated_by",
    "updated_at",
    "version",
]


class _Api:
    """One principal's calls to the server under test."""

    def __init__(self, url: str, token: str, org: str, ns: str) -> None:
        self.url, self.org, self.ns = url, org, ns
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, op: str, **body: Any) -> httpx.Response:
        sent = {"org": self.org, "namespace": self.ns, **body}
        # An erasure under the Postgres authority first waits out every copier.
        return httpx.post(f"{self.url}/v1/{op}", json=sent, headers=self.headers, timeout=300.0)

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.call(op, **body)
        assert r.status_code == 200, r.text[:600]
        return r.json()

    def live(self, uri: str) -> bool:
        got = self.ok("knowledge.get", source_uri=uri)
        return bool(got.get("found")) and not got.get("superseded")

    def add(self, uri: str, *, original: bytes | None = None) -> None:
        """A document at `uri`; with `original`, uploaded with those bytes."""
        body: dict[str, Any] = {
            "source_uri": uri,
            "title": uri,
            "content": f"Planning notes of {uri}.\n\nThey name the launch date and its owner.",
        }
        if original is not None:
            body["original_bytes_b64"] = base64.b64encode(original).decode()
        self.ok("knowledge.add", **body)


def _admin(url: str, mint: Any, org: str, ns: str) -> _Api:
    token = mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject="ana@acme.com",
        is_service_account=False,
    )
    return _Api(url, token, org, ns)


def _place(api: _Api, *uris: str) -> str:
    out = api.ok(
        "knowledge.legal_hold.place",
        reason="Matter 2026-14",
        targets=[{"kind": "document", "value": u} for u in uris],
    )
    assert out["placed"] is True, out
    return str(out["hold"]["hold_id"])


def _release(api: _Api, hold_id: str) -> dict[str, Any]:
    """A release confirmed with its dry run's hash."""
    preview = api.ok("knowledge.legal_hold.release", hold_id=hold_id, dry_run=True)
    digest = preview["would_run"]["preview_sha256"]
    return api.ok(
        "knowledge.legal_hold.release", hold_id=hold_id, confirm=hold_id, preview_sha256=digest
    )


def _rows(ch_client: Any, table: str, org: str, ns: str, uri: str) -> int:
    return int(
        ch_client.query(
            f"SELECT count() FROM {table} WHERE org = {{o:String}} AND namespace = {{n:String}}"
            " AND source_uri = {u:String}",
            parameters={"o": org, "n": ns, "u": uri},
        ).result_rows[0][0]
    )


_HOLD_TIMES = ("placed_at", "updated_at", "released_at", "erased_at")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _hold_fields(row: dict[str, Any]) -> dict[str, Any]:
    """A hold row to compare across the stores: each time as milliseconds since the epoch
    and each target as (kind, value, source_id), whichever way a driver hands them."""
    out = dict(row)
    for column in _HOLD_TIMES:
        at = out[column]
        if at is not None:
            at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
            out[column] = (at - _EPOCH) // timedelta(milliseconds=1)
    out["targets"] = [
        (t["kind"], t["value"], t["source_id"]) if isinstance(t, dict) else tuple(t)
        for t in out["targets"]
    ]
    return out


def hold_rows(ch_client: Any, org: str) -> dict[tuple[str, int], dict[str, Any]]:
    """Every column of the newest ClickHouse row of each hold of `org`:
    (namespace, hold number) -> the row."""
    from server.knowledge.store import pg_legal_holds

    got = ch_client.query(
        f"SELECT {', '.join(pg_legal_holds.COLUMNS)} FROM loom.legal_holds FINAL "
        "WHERE org = {o:String}",
        parameters={"o": org},
    )
    rows = [dict(zip(got.column_names, r, strict=True)) for r in got.result_rows]
    return {(r["namespace"], r["hold_no"]): _hold_fields(r) for r in rows}


async def recorded_holds(org: str) -> dict[tuple[str, int], dict[str, Any]]:
    """The same of the org's record in Postgres, read as a reconcile reads it."""
    from server.knowledge.store import pg_legal_holds

    rows = await pg_legal_holds.page((org, "", 0), 10_000)
    return {(r["namespace"], r["hold_no"]): _hold_fields(r) for r in rows if r["org"] == org}


def _versions_left(ch_client: Any, org: str, ns: str, uri: str) -> int:
    """`loom.chunk_terms` rows of the document's versions, its posting rows included
    (they store no address)."""
    return int(
        ch_client.query(
            "SELECT count() FROM loom.chunk_terms WHERE org = {o:String} AND namespace ="
            " {n:String} AND version_id IN (SELECT DISTINCT version_id FROM loom.chunk_terms"
            " WHERE org = {o:String} AND namespace = {n:String} AND source_uri = {u:String})",
            parameters={"o": org, "n": ns, "u": uri},
        ).result_rows[0][0]
    )


async def _leg(org: str, ns: str) -> int:
    """One release-leg call over this namespace's waiting erasures: the rows it finished,
    with none left for a later call."""
    from server.erasure.app import hold_waits

    async with stores():
        released = await hold_waits.run_released(org, ns)
    assert not released.left, released
    return released.finished


async def _census(org: str, scope_type: str, scope: str | list[str]) -> dict[str, int]:
    """The scope's census once more, less `loom.read_receipts`: the test's own reads since
    the erasure wrote receipts in the namespace. A list of namespaces is one namespace
    scope."""
    from server.erasure.app import saga_steps
    from server.erasure.store import census

    async with stores():
        spellings = (
            await saga_steps.folded_spellings(org, str(scope)) if scope_type == "user_id" else None
        )
        out = await census.residue_census(
            org, scope_type, scope, contact_keys=[], spellings=spellings
        )
    out.pop("loom.read_receipts", None)
    return out


def _left(census: dict[str, int]) -> dict[str, int]:
    return {table: n for table, n in census.items() if n}


async def _kept_left(out: dict[str, Any]) -> dict[str, int]:
    """What an erasure's census found left, as its ledger row keeps it: the answer
    withholds its counts from its signed-in caller (`counts_withheld`)."""
    erasure_counts.withheld(out)
    return _left(await asyncio.to_thread(erasure_counts.ledger_census, None, out["erasure_id"]))


def _kept_holds(status: dict[str, Any]) -> tuple[int, dict[tuple[str, str], int]]:
    """The documents of the erasure `status` answers that holds kept, and those still
    waiting per (namespace, hold), as its waiting rows keep them: the status names the
    holds, with these counts for a namespace erasure, and withholds a user erasure's from
    its signed-in caller (`counts_withheld`)."""
    assert status["counts_withheld"] is True, status
    held, waiting = erasure_counts.held_documents(None, status["org"], status["erasure_id"])
    told = status["scope_type"] in count_readers.SCOPES
    assert status.get("held_skipped") == ((held or None) if told else None), status
    for w in status.get("waiting_on_holds") or []:
        kept = waiting.get((w["namespace"], w["hold_id"]), 0) if told else 0
        assert w["documents"] == kept, status
    return held, waiting


def _seed_unreadable(ch_client: Any, org: str, ns: str) -> None:
    """A hold whose target kind this build does not know: every document is held."""
    now = datetime.now(UTC).replace(tzinfo=None)
    ch_client.insert(
        "loom.legal_holds",
        [
            [
                org,
                ns,
                999,
                "active",
                "Matter 2026-14",
                [("person", "x", "")],
                "human:ana@acme.com",
                now,
                "human:ana@acme.com",
                now,
                time.time_ns(),
            ]
        ],
        column_names=COLUMNS,
    )


@pytest.mark.slow
async def test_a_namespace_erasure_skips_a_held_document_and_finishes_when_released(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("eraseheld"), uuid.uuid4().hex[:6]
    ns = f"eh-{tag}"
    held, free = f"doc://held-{tag}.md", f"doc://free-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(held)
    api.add(free)
    listed = api.ok("knowledge.legal_hold.list")
    assert listed["placement"] == "open"
    assert _place(api, held) == "H-1"
    assert _versions_left(ch_client, org, ns, held) > 0

    out = api.ok(
        "erasure.request", scope_type="namespace", scope_value=ns, requester="ops@acme.com"
    )
    assert out["status"] == "completed", out
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert _kept_holds(status)[0] == 1
    assert status["waiting_on_holds"] == [
        {"hold_id": "H-1", "namespace": ns, "documents": 1, "turns": 0}
    ]
    assert _kept_holds(status)[1] == {(ns, "H-1"): 1}
    assert status["holds_partial"] is False
    # The request's answer says the same as the status read after it.
    for field in ("held_skipped", "waiting_on_holds", "holds_partial"):
        assert out.get(field) == status.get(field), field
    # The held document stays whole, chunk terms and posting rows included; the other is
    # gone, and the census passed without counting what the hold keeps.
    assert api.live(held) and not api.live(free)
    assert _rows(ch_client, "loom.chunks", org, ns, held) > 0
    assert _versions_left(ch_client, org, ns, held) > 0
    assert _rows(ch_client, "loom.documents", org, ns, free) == 0
    # The coded copy of each of the held document's chunk vectors stays with its chunk.
    copied = _rows(ch_client, "loom.chunk_ivf", org, ns, held)
    assert copied == _rows(ch_client, "loom.chunks", org, ns, held)
    assert _rows(ch_client, "loom.chunk_ivf", org, ns, free) == 0
    assert await _kept_left(out) == {}
    got = api.ok("knowledge.legal_hold.get", hold_id="H-1")
    (waiting,) = got["hold"]["waiting_erasures"]
    assert (waiting["erasure_id"], waiting["documents"]) == (out["erasure_id"], 1)
    # The namespace stays while the hold keeps a document of it.
    refused = api.call("namespace.delete")
    assert refused.status_code == 423, refused.text[:400]
    assert refused.json()["detail"]["hold_ids"] == ["H-1"]
    if pg.enabled():
        # The record holds the hold the erasure outlived as ClickHouse does, field for
        # field: active, marked erased, with its matter and target.
        async with stores():
            recorded = await recorded_holds(org)
        assert recorded == hold_rows(ch_client, org)
        (row,) = recorded.values()
        assert row["state"] == "active" and row["erased_at"] is not None
        assert (row["reason"], row["targets"]) == ("Matter 2026-14", [("document", held, "")])

    released = _release(api, "H-1")
    assert released["released"] is True
    if pg.enabled():
        # The release wrote it scrubbed, in the record too: its number and times only.
        async with stores():
            recorded = await recorded_holds(org)
        assert recorded == hold_rows(ch_client, org)
        (row,) = recorded.values()
        assert (row["state"], row["reason"], row["targets"]) == ("released", "", [])
        assert row["placed_by"] == row["updated_by"] == row["released_by"] == ""
        assert row["released_at"] is not None and row["erased_at"] is not None
    assert await _leg(org, ns) == 1
    for table in ("loom.documents", "loom.chunks", "loom.chunk_ivf"):
        assert _rows(ch_client, table, org, ns, held) == 0, table
    assert ch_client.query(
        "SELECT count() FROM loom.chunk_terms WHERE org = {o:String} AND namespace = {n:String}",
        parameters={"o": org, "n": ns},
    ).result_rows == [(0,)]
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert "waiting_on_holds" not in status and _kept_holds(status) == (1, {})
    assert _left(await _census(org, "namespace", ns)) == {}
    assert await _leg(org, ns) == 0


def _shadow_set(ch_client: Any, org: str, ns: str, entry: str) -> int:
    """The label set of `entry` in `ns`'s derived shadow, stored as a server stores one
    (`sequential_quorum_insert_settings`), so a sequentially consistent read on any replica
    sees it; its id. Stored before a test's first call, a process that keeps the org's
    label state reads the org as one that may hold a labelled row."""
    set_id = set_ids.set_id((entry,))
    ch_client.insert(
        "loom.label_sets",
        [[org, shadow_of(ns), set_id, [entry], "test-suite", 0]],
        column_names=["org", "namespace", "label_set_id", "input_namespaces", "actor", "removed"],
        settings=sequential_quorum_insert_settings(),
    )
    return set_id


def _shadow_document(ch_client: Any, org: str, ns: str, uri: str, entry: str) -> None:
    """The document at `uri` stored again in `ns`'s derived shadow labelled `entry`, with
    the label set it needs (`_shadow_set`)."""
    set_id = set_ids.set_id((entry,))
    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE ({shadow:String} AS namespace,"
        " [{entry:String}] AS input_namespaces, {sid:UInt64} AS label_set_id)"
        " FROM (SELECT * FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String})",
        parameters={
            "org": org,
            "ns": ns,
            "uri": uri,
            "shadow": shadow_of(ns),
            "entry": entry,
            "sid": set_id,
        },
    )
    _shadow_set(ch_client, org, ns, entry)


@pytest.mark.slow
async def test_a_label_namespaces_erasure_keeps_a_held_shadow_document_until_the_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A document of a namespace stored in its derived shadow, labelled with another
    namespace, is kept by the namespace's hold from that namespace's erasure, through
    release-leg passes while the hold is active, and taken once it is released; the
    namespace's own plain copy stays."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("eraseheldl"), uuid.uuid4().hex[:6]
    ns, label = f"ehs-{tag}", f"ehl-{tag}"
    uri = f"doc://labelled-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    _shadow_document(ch_client, org, ns, uri, f"{label}#0")
    erasing = _admin(control_plane_url, mint_test_token, org, label)
    erasing.ok("memory.set", agent="a", memory_key="seed", value="a note of the label")
    assert _place(api, uri) == "H-1"

    out = erasing.ok(
        "erasure.request", scope_type="namespace", scope_value=label, requester="ops@acme.com"
    )
    assert out["status"] == "completed", out
    assert _rows(ch_client, "loom.documents", org, shadow_of(ns), uri) > 0
    assert await _leg(org, shadow_of(ns)) == 0

    _release(api, "H-1")
    assert await _leg(org, shadow_of(ns)) == 1
    assert _rows(ch_client, "loom.documents", org, shadow_of(ns), uri) == 0
    assert api.live(uri)


@pytest.mark.slow
async def test_a_users_erasure_skips_their_held_upload_and_finishes_when_released(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("eraseheldu"), uuid.uuid4().hex[:6]
    ns, user = f"ehu-{tag}", f"u-{tag}"
    held, own = f"doc://upload-{tag}.md", f"doc://own-{tag}.md"
    writer = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=f"{user}@acme.com",
        read_user_id=user,
        is_service_account=False,
    )
    author = _Api(control_plane_url, writer, org, ns)
    author.add(held)
    author.add(own)
    api = _admin(control_plane_url, mint_test_token, org, ns)
    assert _place(api, held) == "H-1"

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert status["waiting_on_holds"] == [
        {"hold_id": "H-1", "namespace": ns, "documents": 0, "turns": 0}
    ]
    assert _kept_holds(status)[1] == {(ns, "H-1"): 1}
    assert api.live(held) and not api.live(own)
    assert await _kept_left(out) == {}

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    assert not api.live(held)
    assert _rows(ch_client, "loom.documents", org, ns, held) == 0
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert "waiting_on_holds" not in status
    assert _left(await _census(org, "user_id", user)) == {}


@contextlib.contextmanager
def _signed_in(org: str, namespaces: tuple[str, ...], user: str, op: str) -> Iterator[None]:
    """`user` signed in as a person who writes `namespaces` and calls `op`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.observability import invocation
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=user,
            org=org,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        with invocation.http_call({}, op):
            yield
    finally:
        set_current_auth(before)


@contextlib.asynccontextmanager
async def _as_person(
    org: str, namespaces: tuple[str, ...], user: str, op: str
) -> AsyncIterator[None]:
    """This process's stores, with `user` signed in (`_signed_in`)."""
    async with stores():
        with _signed_in(org, namespaces, user, op):
            yield


async def _protect(org: str, ns: str, user: str, uris: list[str], monkeypatch: Any) -> None:
    """`user` protects the documents at `uris`, in this process: protection is a person's
    act on a server that requires sign-in, which these parts' server does not."""
    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app import document_rules
    from server.knowledge.app.writes import handle_knowledge_update_metadata
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)

    async with _as_person(org, (ns,), user, "knowledge.update_metadata"):
        for uri in uris:
            out = await handle_knowledge_update_metadata(
                KnowledgeUpdateMetadataInput(org=org, namespace=ns, source_uri=uri, protected=True)
            )
            assert out.protected_by == f"human:{user}", out


async def _move(org: str, ns: str, to: str, user: str, uri: str) -> tuple[bool, str]:
    """`user` moves the document at `uri` from `ns` to `to`, in this process as `_protect`
    protects: only a person moves a protected document. (moved, reason)."""
    from server.knowledge.api.models_knowledge import KnowledgeMoveInput
    from server.knowledge.app.move import handle_knowledge_move

    async with _as_person(org, (ns, to), user, "knowledge.move"):
        out = await handle_knowledge_move(
            KnowledgeMoveInput(org=org, namespace=ns, to_namespace=to, source_uris=[uri])
        )
    assert out.found, out
    (result,) = out.results
    return result.moved, result.reason


async def _protected_docs(
    control_plane_url: str, mint_test_token: Any, monkeypatch: Any, prefix: str
) -> tuple[_Api, str, str, str, str]:
    """(admin, namespace, user, held, free): two documents the admin wrote and the user
    protected, the first under hold H-1."""
    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, user = f"ehp-{tag}", f"u-{tag}@acme.com"
    held, free = f"doc://held-{tag}.md", f"doc://free-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(held)
    api.add(free)
    await _protect(org, ns, user, [held, free], monkeypatch)
    assert _place(api, held) == "H-1"
    return api, ns, user, held, free


def _protector(api: _Api, uri: str) -> str:
    got = api.ok("knowledge.get", source_uri=uri)
    assert got["found"] and not got.get("superseded"), got
    return str(got["protected_by"])


@pytest.mark.slow
async def test_a_users_name_on_a_held_document_stays_until_the_hold_is_released(
    control_plane_url: str, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's erasure blanks who protected the documents others wrote. A held one keeps
    the user's name and waits with the erasure, the unheld one beside it loses the name,
    and the census passes; the release leg then blanks the name on the held one, which
    stays."""
    api, ns, user, held, free = await _protected_docs(
        control_plane_url, mint_test_token, monkeypatch, "eraseheldp"
    )

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    # The rewrite of the name is a step of its own, run after the documents step.
    assert {"documents.tombstone", "document_people.scrub"} <= set(out["steps_completed"])
    ran = [step["step"] for step in out["steps"]]
    # After the rewrite come the record of held documents and the census. Only the
    # removal from a pre-copy, a step of the ClickHouse authority, stands between.
    late = ran[ran.index("document_people.scrub") :]
    assert [step for step in late if step != "authority_copy.forget"] == [
        "document_people.scrub",
        "erasure_hold_waits.record",
        "verify.residue",
    ]
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert status["waiting_on_holds"] == [
        {"hold_id": "H-1", "namespace": ns, "documents": 0, "turns": 0}
    ]
    assert _kept_holds(status)[1] == {(ns, "H-1"): 1}
    assert _protector(api, held) == f"human:{user}"
    assert _protector(api, free) == "<erased>"
    assert await _kept_left(out) == {}

    _release(api, "H-1")
    assert await _leg(api.org, ns) == 1
    assert _protector(api, held) == "<erased>"
    assert "waiting_on_holds" not in api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert _left(await _census(api.org, "user_id", user)) == {}


@pytest.mark.slow
async def test_a_document_an_erasure_waits_on_moves_only_after_the_release_leg(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between a hold's release and the release leg, the held document still names the
    erased user, and the leg rewrites only its address: `knowledge.move` answers `erased`
    and leaves it there. Once the leg ran the move goes through, and no document row of
    the org names the user."""
    api, ns, user, held, _free = await _protected_docs(
        control_plane_url, mint_test_token, monkeypatch, "eraseheldm"
    )
    to, mover = f"{ns}-to", "ana@acme.com"
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    _release(api, "H-1")

    assert await _move(api.org, ns, to, mover, held) == (False, "erased")
    assert _protector(api, held) == f"human:{user}"
    # The refused move leaves nothing of the document where it would have gone.
    for table in ("loom.documents", "loom.chunks"):
        assert _rows(ch_client, table, api.org, to, held) == 0, table

    assert await _leg(api.org, ns) == 1
    assert _protector(api, held) == "<erased>"
    assert await _move(api.org, ns, to, mover, held) == (True, "")
    there = _admin(control_plane_url, mint_test_token, api.org, to)
    assert _protector(there, held) == "<erased>"
    assert _left(await _census(api.org, "user_id", user)) == {}
    assert ch_client.query(
        "SELECT count() FROM loom.documents WHERE org = {o:String} AND protected_by = {p:String}",
        parameters={"o": api.org, "p": f"human:{user}"},
    ).result_rows == [(0,)]


async def _a_protected_doc(
    control_plane_url: str, mint_test_token: Any, monkeypatch: Any, prefix: str
) -> tuple[_Api, str, str, str]:
    """(admin, namespace, user, uri): a document the admin wrote and the user protected,
    under no hold."""
    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, user, uri = f"ewr-{tag}", f"u-{tag}@acme.com", f"doc://plan-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    await _protect(org, ns, user, [uri], monkeypatch)
    return api, ns, user, uri


def _protectors(ch_client: Any, org: str, ns: str, uri: str) -> set[str]:
    """Who protected the document, over every stored version of it (a merge may have
    left fewer than were written)."""
    return {
        str(by)
        for (by,) in ch_client.query(
            "SELECT DISTINCT protected_by FROM loom.documents WHERE org = {o:String}"
            " AND namespace = {n:String} AND source_uri = {u:String} AND protected_by != ''",
            parameters={"o": org, "n": ns, "u": uri},
        ).result_rows
    }


def _upsert_as(api: _Api, writer: str, uri: str) -> Callable[[], Awaitable[Any]]:
    """A person's `knowledge.upsert` of new text at `uri`, in this process."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    async def write() -> Any:
        with _signed_in(api.org, (api.ns,), writer, "knowledge.upsert"):
            return await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=api.org,
                    namespace=api.ns,
                    source_uri=uri,
                    title=uri,
                    content="Planning notes, second draft.\n\nThe launch moved by a week.",
                )
            )

    return write


@pytest.mark.slow
async def test_a_write_that_read_before_a_users_erasure_stores_no_name_after_it(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write reads its document, and embeds, before a user's erasure rewrites the
    protector's name in place; it takes its claim once the erasure has completed. The
    version it stores holds `<erased>`, as every older one does, and the census counts
    nothing: the erasure's rewrite is over, so a name stored now would stay."""
    from server.knowledge.app import vector_reuse

    api, ns, user, uri = await _a_protected_doc(
        control_plane_url, mint_test_token, monkeypatch, "erasewrite"
    )
    embedding, go = asyncio.Event(), asyncio.Event()
    embed = vector_reuse.embed_reusing

    async def held_embedding(*args: Any, **kw: Any) -> Any:
        embedding.set()  # the write has read its document; its claim comes after this
        await go.wait()
        return await embed(*args, **kw)

    monkeypatch.setattr(vector_reuse, "embed_reusing", held_embedding)
    async with stores():
        write = asyncio.create_task(_upsert_as(api, "bo@acme.com", uri)())
        await asyncio.wait_for(embedding.wait(), 120)
        assert _protectors(ch_client, api.org, ns, uri) == {f"human:{user}"}

        out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
        assert out["status"] == "completed", out
        assert _protectors(ch_client, api.org, ns, uri) == {"<erased>"}

        go.set()
        written = await asyncio.wait_for(write, 120)
    assert (written.outcome, written.revision) == ("published", 2)
    assert _protectors(ch_client, api.org, ns, uri) == {"<erased>"}
    assert _protector(api, uri) == "<erased>"
    assert _left(await _census(api.org, "user_id", user)) == {}


async def _step_beside_a_write(
    api: _Api, user: str, uri: str, monkeypatch: Any, rewritten_once: Callable[[], Awaitable[None]]
) -> tuple[Any, int]:
    """A person's write of `uri` held under its document's claim, with the row read
    under it, while the rewrite of `user`'s name runs in this process. Once the step waits on
    that claim `rewritten_once` runs, inside this process's stores, and the write is let
    go. (the write's answer, the versions the step rewrote)."""
    from server.erasure.app import saga_steps
    from server.knowledge.app import source_claims

    claimed, go, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    heads_under_claim = source_claims.heads_under_claim

    async def held_under_the_claim(*args: Any, **kw: Any) -> Any:
        heads = await heads_under_claim(*args, **kw)
        claimed.set()  # read under the claim; the row is stored once the step waits
        await go.wait()
        return heads

    async def polled(_seconds: float) -> None:
        waiting.set()  # the step found the write's claim live
        await asyncio.sleep(0.05)

    monkeypatch.setattr(source_claims, "heads_under_claim", held_under_the_claim)
    async with stores():
        write = asyncio.create_task(_upsert_as(api, "bo@acme.com", uri)())
        await asyncio.wait_for(claimed.wait(), 120)
        step = asyncio.create_task(
            saga_steps._step_scrub_document_people_by_user(api.org, user, sleep=polled)
        )
        await asyncio.wait_for(waiting.wait(), 120)
        # The first rewrite is in, and the step does not end while the write runs.
        await rewritten_once()
        assert not step.done()

        go.set()
        written = await asyncio.wait_for(write, 120)
        return written, await asyncio.wait_for(step, 120)


@pytest.mark.slow
async def test_a_users_name_rewrite_waits_for_a_write_under_its_claim_and_rewrites_again(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write holds its document's claim, with the row read under it, while a user's
    `document_people.scrub` rewrites the protector's name in place: the write then stores
    the name it read. The step waits for that claim, finds the name again and rewrites it, so it
    ends only after the write and leaves no version that names the user. Under the
    Postgres authority the case below runs the same step and asserts the head too."""
    from server.core import pg

    if pg.enabled():
        pytest.skip("under Postgres the case below runs the same step and asserts the head too")
    api, ns, user, uri = await _a_protected_doc(
        control_plane_url, mint_test_token, monkeypatch, "erasewait"
    )

    async def rewritten_once() -> None:
        assert _protectors(ch_client, api.org, ns, uri) == {"<erased>"}

    written, rewritten = await _step_beside_a_write(api, user, uri, monkeypatch, rewritten_once)
    assert rewritten == 2  # a version at each rewrite
    assert (written.outcome, written.revision) == ("published", 2)
    assert _protectors(ch_client, api.org, ns, uri) == {"<erased>"}
    assert _protector(api, uri) == "<erased>"  # the version the write stored
    assert _left(await _census(api.org, "user_id", user)) == {}


async def _head(org: str, ns: str, uri: str) -> dict[str, Any]:
    """The document's head row under the Postgres authority."""
    async with pg.transaction() as conn:
        row = await conn.fetchval(
            "SELECT row FROM loom.knowledge_heads"
            " WHERE org = $1 AND namespace = $2 AND source_uri = $3",
            org,
            ns,
            uri,
        )
    return dict(row)


@pytest.mark.slow
async def test_under_postgres_a_users_name_rewrite_waits_for_a_write_under_its_claim(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a write holds its document's claim, with the head
    read under it, while a user's `document_people.scrub` rewrites the protector's name in the
    head and on ClickHouse's versions: the write then commits the name it read as the
    document's head. The step waits for that claim, finds the name in the head again and
    rewrites it, so it ends only after the write, and the head and every ClickHouse
    version hold `<erased>`. The test's own writes are published before the step runs,
    so the step meets no delivery still owed."""
    pg.enabled() or pytest.skip("this process does not run the Postgres authority")
    api, ns, user, uri = await _a_protected_doc(
        control_plane_url, mint_test_token, monkeypatch, "erasewaitpg"
    )

    async def rewritten_once() -> None:
        head = await _head(api.org, ns, uri)
        assert (int(head["revision"]), head["protected_by"]) == (1, "<erased>")
        assert _protectors(ch_client, api.org, ns, uri) == {"<erased>"}

    written, rewritten = await _step_beside_a_write(api, user, uri, monkeypatch, rewritten_once)
    assert rewritten == 2  # a version at each rewrite
    assert (written.outcome, written.revision) == ("published", 2)
    async with stores():
        head = await _head(api.org, ns, uri)
    # The head is the version the write committed, with the name the step rewrote there.
    assert (int(head["revision"]), head["protected_by"]) == (2, "<erased>")
    assert _protectors(ch_client, api.org, ns, uri) == {"<erased>"}
    assert _protector(api, uri) == "<erased>"
    assert _left(await _census(api.org, "user_id", user)) == {}


@pytest.mark.slow
async def test_a_users_name_rewrite_in_pages_blanks_the_name_on_unheld_documents_only(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the held documents do not fit one filter, a user's name rewrite runs outside
    the held namespaces and then over pages of their erasable documents: in a held
    namespace the unheld document loses the user's name, the held one keeps it, and the
    documents' census counts nothing of the user. In this process, so ClickHouse only:
    under the Postgres authority the saga first waits out the copiers."""
    from server.core import pg

    if pg.enabled():
        pytest.skip("the step runs here without the saga's wait for the copiers")
    from server.erasure.app import saga_steps
    from server.erasure.store import census, steps_held

    api, _ns, user, held, free = await _protected_docs(
        control_plane_url, mint_test_token, monkeypatch, "eraseheldpg"
    )
    monkeypatch.setattr(steps_held, "exclusion", lambda _held: None)
    async with stores():
        await saga_steps.beside_holds(
            api.org,
            "user_id",
            user,
            lambda: saga_steps._step_scrub_document_people_by_user(api.org, user),
            user_id=user,
        )
        residue = await census.table_residue(
            api.org, "user", user, contact_keys=[], spellings=[user]
        )
    assert _protector(api, held) == f"human:{user}"
    assert _protector(api, free) == "<erased>"
    assert residue["loom.documents"] == 0
    names = ch_client.query(
        "SELECT DISTINCT source_uri FROM loom.documents WHERE org = {o:String}"
        " AND protected_by = {p:String}",
        parameters={"o": api.org, "p": f"human:{user}"},
    ).result_rows
    assert names == [(held,)]


def test_an_unreadable_hold_refuses_the_erasure_with_nothing_recorded(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("eraseunread"), uuid.uuid4().hex[:6]
    ns = f"ehr-{tag}"
    uri = f"doc://kept-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    _seed_unreadable(ch_client, org, ns)

    r = api.call(
        "erasure.request", scope_type="namespace", scope_value=ns, requester="ops@acme.com"
    )
    assert r.status_code == 503, r.text[:400]
    assert r.json()["detail"]["code"] == "HOLDS_UNREADABLE"
    assert ch_client.query(
        "SELECT count() FROM loom.erasure_requests WHERE org = {o:String}",
        parameters={"o": org},
    ).result_rows == [(0,)]
    assert api.live(uri)


async def test_a_held_repository_namespace_refuses_its_removal_and_stays_listed(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """`code.repo.remove` of a registry repository whose namespace is under legal hold
    answers 423 naming the hold, and the repository is still listed."""
    from server.code.app.index import repo_registry

    org, tag = unique_org("eraseheldr"), uuid.uuid4().hex[:6]
    ns = f"code-ehr-{tag}"
    uri = f"doc://kept-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    assert _place(api, uri) == "H-1"
    async with stores():
        await repo_registry.insert_entry(
            org=org,
            namespace=ns,
            repo=f"it/{ns}",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="member",
        )
    try:
        refused = api.call("code.repo.remove", confirm=ns)
        assert refused.status_code == 423, refused.text[:400]
        assert refused.json()["detail"]["hold_ids"] == ["H-1"]
        # Each web process reads the registry again within its snapshot's lifetime.
        wait_until(
            lambda: ns in {r["namespace"] for r in api.ok("code.repos")["repos"]},
            max_wait=30,
            description="the held repository is listed",
        )
        assert api.live(uri)
    finally:
        ch_client.command(
            "DELETE FROM loom.code_repos WHERE org = {o:String}", parameters={"o": org}
        )
        if pg.enabled():  # the registry's head, under the Postgres authority
            async with stores():
                await pg.execute("DELETE FROM loom.code_repos WHERE org = $1", org)


async def _pg_upload_records(org: str) -> list[tuple[str, str, str]]:
    """The org's upload records under the Postgres authority, the rows of
    `loom.document_uploaders`: (user id, namespace, sha256)."""
    async with stores():
        found = await pg.fetch(
            "SELECT user_id, namespace, sha256 FROM loom.document_uploaders "
            "WHERE org = $1 ORDER BY user_id, namespace, sha256",
            org,
        )
    return [(str(r["user_id"]), str(r["namespace"]), str(r["sha256"])) for r in found]


def _ch_upload_records(ch_client: Any) -> _Records:
    """Reads the org's upload records under the ClickHouse authority, the rows of
    `loom.blob_uploads`: (user id, namespace, sha256)."""

    async def read(org: str) -> list[tuple[str, str, str]]:
        rows = ch_client.query(
            "SELECT DISTINCT user_id, namespace, toString(sha256) AS sha FROM loom.blob_uploads "
            "WHERE org = {o:String} ORDER BY user_id, namespace, sha",
            parameters={"o": org},
        ).result_rows
        return [(str(u), str(n), str(sha)) for u, n, sha in rows]

    return read


def _uploader(url: str, mint: Any, org: str, ns: str, user: str) -> _Api:
    """A person who writes `ns` as the end user `user`."""
    token = mint(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=f"{user}@acme.com",
        read_user_id=user,
        is_service_account=False,
    )
    return _Api(url, token, org, ns)


def _bytes_of(uri: str) -> bytes:
    """An original of the document's own: an upload record is keyed by the hash of the
    bytes, so two documents with the same bytes share one."""
    return f"Original bytes of {uri}".encode()


async def _keeps_only_the_held_originals_record(url: str, mint: Any, records: _Records) -> None:
    """A user uploads two documents to one namespace and a hold keeps one: the erasure
    deletes the upload record of the other's original and keeps the held one's, and its
    census passes; the release leg deletes the held one's, and the census passes again."""
    org, tag = unique_org("eraseheldrec"), uuid.uuid4().hex[:6]
    ns, user = f"ehc-{tag}", f"u-{tag}"
    held, own = f"doc://upload-{tag}.md", f"doc://own-{tag}.md"
    author = _uploader(url, mint, org, ns, user)
    for uri in (held, own):
        author.add(uri, original=_bytes_of(uri))
    kept, erased = ((user, ns, hashlib.sha256(_bytes_of(uri)).hexdigest()) for uri in (held, own))
    assert await records(org) == sorted([kept, erased])
    api = _admin(url, mint, org, ns)
    assert _place(api, held) == "H-1"

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    assert api.live(held) and not api.live(own)
    assert await records(org) == [kept]
    assert await _kept_left(out) == {}

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    assert not api.live(held)
    assert await records(org) == []
    assert _left(await _census(org, "user_id", user)) == {}


async def _keeps_no_record_beside_another_writers_hold(
    url: str, mint: Any, records: _Records
) -> None:
    """A hold keeps another writer's document in the namespace of a user's two uploads,
    and none of the user's: the erasure skips no document, deletes both of the user's
    upload records and leaves the other writer's, and its census passes."""
    org, tag = unique_org("eraseheldoth"), uuid.uuid4().hex[:6]
    ns, user, other = f"eho-{tag}", f"u-{tag}", f"o-{tag}"
    theirs = f"doc://theirs-{tag}.md"
    own = [f"doc://own-{n}-{tag}.md" for n in (1, 2)]
    _uploader(url, mint, org, ns, other).add(theirs, original=_bytes_of(theirs))
    author = _uploader(url, mint, org, ns, user)
    for uri in own:
        author.add(uri, original=_bytes_of(uri))
    of_other = (other, ns, hashlib.sha256(_bytes_of(theirs)).hexdigest())
    of_user = [(user, ns, hashlib.sha256(_bytes_of(uri)).hexdigest()) for uri in own]
    assert await records(org) == sorted([of_other, *of_user])
    api = _admin(url, mint, org, ns)
    assert _place(api, theirs) == "H-1"

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert "waiting_on_holds" not in status and _kept_holds(status) == (0, {})
    assert api.live(theirs) and not any(api.live(uri) for uri in own)
    assert await records(org) == [of_other]
    assert await _kept_left(out) == {}


@pytest.mark.slow
async def test_under_postgres_a_users_erasure_beside_a_hold_keeps_only_the_held_originals_record(
    control_plane_url: str, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _keeps_only_the_held_originals_record(
        control_plane_url, mint_test_token, _pg_upload_records
    )


@pytest.mark.slow
async def test_under_clickhouse_a_users_erasure_beside_a_hold_keeps_only_the_held_originals_record(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _keeps_only_the_held_originals_record(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client)
    )


@pytest.mark.slow
async def test_under_postgres_a_hold_on_another_writers_document_keeps_no_record_of_the_user(
    control_plane_url: str, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _keeps_no_record_beside_another_writers_hold(
        control_plane_url, mint_test_token, _pg_upload_records
    )


@pytest.mark.slow
async def test_under_clickhouse_a_hold_on_another_writers_document_keeps_no_record_of_the_user(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _keeps_no_record_beside_another_writers_hold(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client)
    )


def _original_of(api: _Api, uri: str) -> bytes:
    """The original the document at `uri` serves."""
    r = httpx.get(
        f"{api.url}/v1/knowledge.download",
        params={"org": api.org, "namespace": api.ns, "source_uri": uri},
        headers=api.headers,
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:400]
    return r.content


async def _waits_at_another_writers_held_document(url: str, mint: Any, records: _Records) -> None:
    """Another writer and a user upload the same bytes to one namespace, each as a
    document of their own, and a hold keeps the other writer's. The user's erasure
    erases the user's document, keeps both upload records, waits at the held document
    and passes its census. Once the hold is released the leg finishes that row: the
    user's record is deleted, the other writer's document serves its original with its
    writer's record, and a census of the user counts nothing."""
    org, tag = unique_org("eraseheldsame"), uuid.uuid4().hex[:6]
    ns, user, other = f"ehs-{tag}", f"u-{tag}", f"o-{tag}"
    theirs, own = f"doc://theirs-{tag}.md", f"doc://own-{tag}.md"
    same = _bytes_of(theirs)
    writer = _uploader(url, mint, org, ns, other)
    writer.add(theirs, original=same)
    _uploader(url, mint, org, ns, user).add(own, original=same)
    of_other, of_user = ((who, ns, _sha(same)) for who in (other, user))
    assert await records(org) == sorted([of_other, of_user])
    api = _admin(url, mint, org, ns)
    assert _place(api, theirs) == "H-1"

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert _kept_holds(status)[0] == 1
    assert status["waiting_on_holds"] == [
        {"hold_id": "H-1", "namespace": ns, "documents": 0, "turns": 0}
    ]
    assert _kept_holds(status)[1] == {(ns, "H-1"): 1}
    assert api.live(theirs) and not api.live(own)
    assert await records(org) == sorted([of_other, of_user])
    assert await _kept_left(out) == {}

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    assert api.live(theirs) and _original_of(writer, theirs) == same
    assert await records(org) == [of_other]
    assert _left(await _census(org, "user_id", user)) == {}


async def _takes_the_record_of_shared_bytes_at_the_release(
    url: str, mint: Any, records: _Records
) -> None:
    """A user and another writer upload the same bytes to one namespace, each as a
    document of their own, and a hold keeps the user's. Once the user's erasure ran,
    the hold is released and the leg finished the row, the user's document and upload
    record are gone, the other writer's document serves its original with its writer's
    record, and a census of the user counts nothing."""
    org, tag = unique_org("eraseheldshare"), uuid.uuid4().hex[:6]
    ns, user, other = f"ehb-{tag}", f"u-{tag}", f"o-{tag}"
    held, same_bytes = f"doc://held-{tag}.md", f"doc://same-{tag}.md"
    shared = _bytes_of(held)
    _uploader(url, mint, org, ns, user).add(held, original=shared)
    writer = _uploader(url, mint, org, ns, other)
    writer.add(same_bytes, original=shared)
    of_other, of_user = ((who, ns, _sha(shared)) for who in (other, user))
    assert await records(org) == sorted([of_other, of_user])
    api = _admin(url, mint, org, ns)
    assert _place(api, held) == "H-1"

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    assert api.live(held) and await records(org) == sorted([of_other, of_user])
    assert await _kept_left(out) == {}

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    assert not api.live(held)
    assert api.live(same_bytes) and _original_of(writer, same_bytes) == shared
    assert await records(org) == [of_other]
    assert _left(await _census(org, "user_id", user)) == {}


@pytest.mark.slow
async def test_under_postgres_a_users_record_of_bytes_a_held_document_of_another_writer_names_goes_at_the_release(
    control_plane_url: str, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _waits_at_another_writers_held_document(
        control_plane_url, mint_test_token, _pg_upload_records
    )


@pytest.mark.slow
async def test_under_clickhouse_a_users_record_of_bytes_a_held_document_of_another_writer_names_goes_at_the_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _waits_at_another_writers_held_document(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client)
    )


@pytest.mark.slow
async def test_under_postgres_a_users_record_of_bytes_a_released_document_shares_goes_at_the_release(
    control_plane_url: str, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _takes_the_record_of_shared_bytes_at_the_release(
        control_plane_url, mint_test_token, _pg_upload_records
    )


@pytest.mark.slow
async def test_under_clickhouse_a_users_record_of_bytes_a_released_document_shares_goes_at_the_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _takes_the_record_of_shared_bytes_at_the_release(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client)
    )


# Reads the hashes of an org's stored originals.
_Originals = Callable[[str], Awaitable[list[str]]]


def _ch_originals(ch_client: Any) -> _Originals:
    """Reads the org's stored originals, the rows of `loom.document_blobs`: their hashes."""

    async def read(org: str) -> list[str]:
        rows = ch_client.query(
            "SELECT DISTINCT toString(sha256) AS sha FROM loom.document_blobs "
            "WHERE org = {o:String} ORDER BY sha",
            parameters={"o": org},
        ).result_rows
        return [str(sha) for (sha,) in rows]

    return read


def _pg_originals(ch_client: Any) -> _Originals:
    """`_ch_originals` under the Postgres authority, where each original also has a row of
    `loom.document_catalog`: the catalog names exactly the originals whose bytes are
    stored."""
    stored = _ch_originals(ch_client)

    async def read(org: str) -> list[str]:
        async with stores():
            found = await pg.fetch(
                "SELECT DISTINCT sha256 FROM loom.document_catalog WHERE org = $1", org
            )
        kept = await stored(org)
        assert sorted(str(r["sha256"]) for r in found) == kept
        return kept

    return read


def _sha(original: bytes) -> str:
    return hashlib.sha256(original).hexdigest()


def _upload(api: _Api, original: bytes) -> None:
    """An upload of `original` for a later ingestion, as `api`'s principal."""
    r = httpx.post(
        f"{api.url}/v1/knowledge.upload",
        params={
            "org": api.org,
            "namespace": api.ns,
            "filename": "notes.md",
            "sha256": _sha(original),
        },
        content=original,
        headers=api.headers,
        timeout=60.0,
    )
    assert r.status_code == 201, r.text[:300]


async def _keeps_the_original_of_the_users_unexpired_upload(
    url: str, mint: Any, records: _Records, originals: _Originals
) -> None:
    """A user adds a document with an original and a hold keeps it. The user's erasure
    completes and waits at the document, and the user uploads the same bytes for a later
    ingestion. Once the hold is released and the leg finished the row, the document is
    gone, and the user's upload record of the bytes and the stored original stay: the
    unexpired upload names them."""
    org, tag = unique_org("eraseheldupl"), uuid.uuid4().hex[:6]
    ns, user = f"ehn-{tag}", f"u-{tag}"
    held = f"doc://held-{tag}.md"
    same = _bytes_of(held)
    author = _uploader(url, mint, org, ns, user)
    author.add(held, original=same)
    assert await records(org) == [(user, ns, _sha(same))]
    api = _admin(url, mint, org, ns)
    assert _place(api, held) == "H-1"

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="ops")
    assert out["status"] == "completed", out
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert status["waiting_on_holds"] == [
        {"hold_id": "H-1", "namespace": ns, "documents": 0, "turns": 0}
    ]
    assert _kept_holds(status)[1] == {(ns, "H-1"): 1}
    _upload(author, same)

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    assert not api.live(held)
    assert await records(org) == [(user, ns, _sha(same))]
    assert await originals(org) == [_sha(same)]


@pytest.mark.slow
async def test_under_postgres_a_users_release_keeps_the_original_of_the_users_unexpired_upload(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _keeps_the_original_of_the_users_unexpired_upload(
        control_plane_url, mint_test_token, _pg_upload_records, _pg_originals(ch_client)
    )


@pytest.mark.slow
async def test_under_clickhouse_a_users_release_keeps_the_original_of_the_users_unexpired_upload(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _keeps_the_original_of_the_users_unexpired_upload(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client), _ch_originals(ch_client)
    )


def _write_again(api: _Api, uri: str, original: bytes) -> None:
    """A second version of the document at `uri`, with other text and other bytes."""
    api.ok(
        "knowledge.add",
        source_uri=uri,
        title=uri,
        content=f"Second draft of {uri}.\n\nIt moves the launch date and names a new owner.",
        original_bytes_b64=base64.b64encode(original).decode(),
    )


class _Uploads:
    """A namespace where one user wrote a document twice, each time with other bytes,
    and a second document, and another writer wrote a third."""

    def __init__(self, url: str, mint: Any, prefix: str) -> None:
        self.org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
        self.ns, self.user, other = f"eho-{tag}", f"u-{tag}", f"o-{tag}"
        self.twice, self.second = f"doc://twice-{tag}.md", f"doc://second-{tag}.md"
        self.theirs = f"doc://theirs-{tag}.md"
        self.first, self.rewritten = (
            f"First bytes of {self.twice}".encode(),
            f"Second bytes of {self.twice}".encode(),
        )
        _uploader(url, mint, self.org, self.ns, other).add(
            self.theirs, original=_bytes_of(self.theirs)
        )
        author = _uploader(url, mint, self.org, self.ns, self.user)
        author.add(self.twice, original=self.first)
        _write_again(author, self.twice, self.rewritten)
        author.add(self.second, original=_bytes_of(self.second))
        self.of_other = (other, self.ns, _sha(_bytes_of(self.theirs)))
        self.api = _admin(url, mint, self.org, self.ns)

    def records(self, *originals: bytes) -> list[tuple[str, str, str]]:
        """The other writer's upload record, and the user's of `originals`."""
        return sorted([self.of_other, *((self.user, self.ns, _sha(o)) for o in originals)])

    def stored(self, *originals: bytes) -> list[str]:
        """The other writer's original, and `originals`."""
        return sorted([self.of_other[2], *map(_sha, originals)])

    def erase(self) -> dict[str, Any]:
        out = self.api.ok(
            "erasure.request", scope_type="user_id", scope_value=self.user, requester="ops"
        )
        assert out["status"] == "completed", out
        return out


async def _erases_the_replaced_original(
    url: str, mint: Any, records: _Records, originals: _Originals
) -> None:
    """A hold keeps the user's second document. The erasure erases both originals of the
    document the user wrote twice, the one its head no longer names included, with their
    upload records, keeps the held document's original and its record, and its census
    passes; the release leg erases those, and the census passes again."""
    w = _Uploads(url, mint, "eraseheldrep")
    held = _bytes_of(w.second)
    assert await records(w.org) == w.records(w.first, w.rewritten, held)
    assert await originals(w.org) == w.stored(w.first, w.rewritten, held)
    assert _place(w.api, w.second) == "H-1"

    out = w.erase()
    assert w.api.live(w.second) and not w.api.live(w.twice)
    assert await records(w.org) == w.records(held)
    assert await originals(w.org) == w.stored(held)
    assert await _kept_left(out) == {}

    _release(w.api, "H-1")
    assert await _leg(w.org, w.ns) == 1
    assert await records(w.org) == w.records()
    assert await originals(w.org) == w.stored()
    assert _left(await _census(w.org, "user_id", w.user)) == {}


async def _keeps_none_of_the_users_originals(
    url: str, mint: Any, records: _Records, originals: _Originals
) -> None:
    """A hold keeps the other writer's document and none of the user's: while it is
    active the erasure erases every original of the user's with its upload record, skips
    no document and passes its census, and the other writer's original and record stay."""
    w = _Uploads(url, mint, "eraseheldnone")
    assert await originals(w.org) == w.stored(w.first, w.rewritten, _bytes_of(w.second))
    assert _place(w.api, w.theirs) == "H-1"

    out = w.erase()
    status = w.api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert "waiting_on_holds" not in status and _kept_holds(status) == (0, {})
    assert w.api.live(w.theirs)
    assert await records(w.org) == w.records()
    assert await originals(w.org) == w.stored()
    assert await _kept_left(out) == {}


def _store_an_older_version(
    ch_client: Any, w: _Uploads, uri: str, original: bytes, *, days_back: int = 40
) -> None:
    """A version of the document at `uri` below its head, as a stored row: the head's row
    with `original`, one version lower and retired. Of an older month, which no merge
    folds into the head; with `days_back` 0 of the head's own month, where the next merge
    of the partition drops it."""
    ch_client.command("OPTIMIZE TABLE loom.documents FINAL")
    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE ({named:String} AS blob_path, "
        "version - 1 AS version, ingested_at - toIntervalDay({back:UInt32}) AS ingested_at, "
        "toNullable(now() - toIntervalDay(greatest({back:UInt32}, 1) - 1)) AS superseded_at) "
        "FROM loom.documents FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND source_uri = {u:String}",
        parameters={"named": _sha(original), "back": days_back, "o": w.org, "n": w.ns, "u": uri},
    )
    assert _rows(ch_client, "loom.documents", w.org, w.ns, uri) == 2


def _store_the_first_version(ch_client: Any, w: _Uploads, *, days_back: int = 40) -> None:
    """The first version of the document written twice, as a stored row
    (`_store_an_older_version`)."""
    _store_an_older_version(ch_client, w, w.twice, w.first, days_back=days_back)


async def _keeps_an_older_versions_original(
    url: str, mint: Any, ch_client: Any, records: _Records, originals: _Originals
) -> None:
    """A hold keeps the document the user wrote twice, whose first version is still
    stored: the erasure keeps both of its originals with the user's upload records of
    them and erases the user's other original; the release leg erases both, and the
    census passes."""
    w = _Uploads(url, mint, "eraseheldold")
    _store_the_first_version(ch_client, w)
    assert _place(w.api, w.twice) == "H-1"

    out = w.erase()
    assert w.api.live(w.twice) and not w.api.live(w.second)
    assert await records(w.org) == w.records(w.first, w.rewritten)
    assert await originals(w.org) == w.stored(w.first, w.rewritten)
    assert await _kept_left(out) == {}

    _release(w.api, "H-1")
    assert await _leg(w.org, w.ns) == 1
    assert await records(w.org) == w.records()
    assert await originals(w.org) == w.stored()
    assert _left(await _census(w.org, "user_id", w.user)) == {}


@pytest.mark.slow
async def test_under_postgres_a_users_erasure_beside_a_hold_erases_their_replaced_original(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _erases_the_replaced_original(
        control_plane_url, mint_test_token, _pg_upload_records, _pg_originals(ch_client)
    )


@pytest.mark.slow
async def test_under_clickhouse_a_users_erasure_beside_a_hold_erases_their_replaced_original(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _erases_the_replaced_original(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client), _ch_originals(ch_client)
    )


@pytest.mark.slow
async def test_under_postgres_a_hold_on_another_writers_document_keeps_none_of_the_users_originals(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _keeps_none_of_the_users_originals(
        control_plane_url, mint_test_token, _pg_upload_records, _pg_originals(ch_client)
    )


@pytest.mark.slow
async def test_under_clickhouse_a_hold_on_another_writers_document_keeps_none_of_the_users_originals(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _keeps_none_of_the_users_originals(
        control_plane_url, mint_test_token, _ch_upload_records(ch_client), _ch_originals(ch_client)
    )


@pytest.mark.slow
async def test_under_postgres_an_older_version_of_a_held_document_keeps_its_original_until_the_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    await _keeps_an_older_versions_original(
        control_plane_url, mint_test_token, ch_client, _pg_upload_records, _pg_originals(ch_client)
    )


@pytest.mark.slow
async def test_under_clickhouse_an_older_version_of_a_held_document_keeps_its_original_until_the_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if pg.enabled():
        pytest.skip("the upload records are ClickHouse rows under that authority")
    await _keeps_an_older_versions_original(
        control_plane_url,
        mint_test_token,
        ch_client,
        _ch_upload_records(ch_client),
        _ch_originals(ch_client),
    )


async def _step(org: str, user: str, name: str) -> None:
    """The step `name` of the user's erasure, in this process, beside the holds as the
    saga runs it."""
    from server.erasure.app import saga_steps

    run = dict(saga_steps.USER_STEPS)[name]
    async with stores():
        await saga_steps.beside_holds(org, "user_id", user, lambda: run(org, user), user_id=user)


async def _uploads_counted(org: str, user: str) -> int:
    """The user's upload records their census counts under the Postgres authority."""
    return (await _census(org, "user_id", user))["pg:loom.document_uploaders"]


async def _erases_an_original_whole_once_its_version_merges(
    url: str, mint: Any, ch_client: Any, *, between: bool
) -> None:
    """A hold keeps the document the user wrote twice in one month, both versions stored,
    and the documents step keeps both originals. The first version's row then merges away:
    with `between`, before the catalog step runs; else after the two steps, where the
    census counts the user's upload record of its original and the catalog step runs
    alone, as a resume runs it. Either way the catalog step erases that original whole,
    bytes, catalog row and upload record, and the original the head names keeps all
    three."""
    records, originals = _pg_upload_records, _pg_originals(ch_client)
    w = _Uploads(url, mint, "eraseheldmrg")
    _store_the_first_version(ch_client, w, days_back=0)
    assert _place(w.api, w.twice) == "H-1"
    both = (w.first, w.rewritten)

    await _step(w.org, w.user, "documents.tombstone")
    assert await originals(w.org) == w.stored(*both)
    if not between:
        await _step(w.org, w.user, "pg_document_catalog.delete")
        assert await records(w.org) == w.records(*both)
        assert await originals(w.org) == w.stored(*both)
        assert await _uploads_counted(w.org, w.user) == 0
    ch_client.command("OPTIMIZE TABLE loom.documents FINAL")
    assert _rows(ch_client, "loom.documents", w.org, w.ns, w.twice) == 1
    if not between:
        assert await _uploads_counted(w.org, w.user) == 1
    await _step(w.org, w.user, "pg_document_catalog.delete")
    assert await records(w.org) == w.records(w.rewritten)
    assert await originals(w.org) == w.stored(w.rewritten)
    assert await _uploads_counted(w.org, w.user) == 0


@pytest.mark.slow
async def test_under_postgres_an_original_whose_version_merges_between_two_steps_goes_whole(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the catalog step runs under the Postgres authority alone")
    await _erases_an_original_whole_once_its_version_merges(
        control_plane_url, mint_test_token, ch_client, between=True
    )


@pytest.mark.slow
async def test_under_postgres_the_catalog_step_run_alone_erases_an_original_whole(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    pg.enabled() or pytest.skip("the catalog step runs under the Postgres authority alone")
    await _erases_an_original_whole_once_its_version_merges(
        control_plane_url, mint_test_token, ch_client, between=False
    )


@pytest.mark.slow
async def test_a_users_originals_past_one_filter_go_before_the_documents_that_name_them(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the held lists do not fit one filter, a user's documents step runs outside
    the held namespaces, then over pages of the user's erasable originals, then over pages
    of their erasable documents. A hold keeps another writer's document and none of the
    user's, so every original of the user's goes with its upload record, as under one
    filter: one no stored version names, which only a page of originals reaches, and one
    with no upload record that an older version of another writer's document names too,
    found through the user's document row while that row is stored. The upload records
    of this world are ClickHouse rows, so it runs under the ClickHouse authority."""
    if pg.enabled():
        pytest.skip("the upload records are Postgres rows under that authority")
    from server.erasure.store import steps_held

    records, originals = _ch_upload_records(ch_client), _ch_originals(ch_client)
    w = _Uploads(control_plane_url, mint_test_token, "eraseheldpgo")
    other, shared = w.of_other[0], w.theirs.replace("theirs", "shared")
    _uploader(control_plane_url, mint_test_token, w.org, w.ns, other).add(
        shared, original=_bytes_of(shared)
    )
    # The other writer's document named the bytes of the user's second document in an
    # older version, and the user's own upload record of them is not stored. The merge
    # before the insert drops the first version of the document the user wrote twice.
    _store_an_older_version(ch_client, w, shared, _bytes_of(w.second))
    assert _rows(ch_client, "loom.documents", w.org, w.ns, w.twice) == 1
    ch_client.command(
        "DELETE FROM loom.blob_uploads WHERE org = {o:String} AND user_id = {u:String} "
        "AND sha256 = {s:String}",
        parameters={"o": w.org, "u": w.user, "s": _sha(_bytes_of(w.second))},
    )
    of_shared = (other, w.ns, _sha(_bytes_of(shared)))
    assert await records(w.org) == sorted([*w.records(w.first, w.rewritten), of_shared])
    assert _place(w.api, w.theirs) == "H-1"

    monkeypatch.setattr(steps_held, "exclusion", lambda _held: None)
    await _step(w.org, w.user, "documents.tombstone")
    assert w.api.live(w.theirs) and w.api.live(shared)
    assert not w.api.live(w.twice) and not w.api.live(w.second)
    assert await records(w.org) == sorted([*w.records(), of_shared])
    assert await originals(w.org) == w.stored(_bytes_of(shared))


@pytest.mark.slow
async def test_under_postgres_an_upload_record_written_while_the_users_step_runs_stays(
    control_plane_url: str, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete of a user's upload records takes a record the user writes
    after the step read their records, or when the census is given a held original the
    user has no upload record of. One hold keeps another writer's document and one of
    the user's two, each uploaded with an original. The user's catalog step runs in this
    process, and between its read of the held scope and its first page the user uploads,
    for the first time, the bytes of the other writer's held document. That record stays
    with the record of the user's held original, the record of their other original
    goes, and the census, which reads its list anew, is given the two held originals and
    counts none. The step runs once more, and the user uploads bytes no held document
    names: that record stays too, the census counts it, and the step run again erases
    the original and deletes the record. Every page is given the erasable originals its
    step read, with the held namespace and its derived shadow, and no held original."""
    pg.enabled() or pytest.skip("the upload records are Postgres rows under that authority")
    from server.erasure.store import steps_pg
    from server.knowledge.store import blobs

    org, tag = unique_org("eraseheldbnd"), uuid.uuid4().hex[:6]
    ns, user, other = f"ehb-{tag}", f"u-{tag}", f"o-{tag}"
    theirs, held, own = (f"doc://{name}-{tag}.md" for name in ("theirs", "held", "own"))
    _uploader(control_plane_url, mint_test_token, org, ns, other).add(
        theirs, original=_bytes_of(theirs)
    )
    author = _uploader(control_plane_url, mint_test_token, org, ns, user)
    for uri in (held, own):
        author.add(uri, original=_bytes_of(uri))
    of_other, kept, erased = (
        (who, ns, _sha(_bytes_of(uri))) for who, uri in ((other, theirs), (user, held), (user, own))
    )
    assert await _pg_upload_records(org) == sorted([of_other, kept, erased])
    api = _admin(control_plane_url, mint_test_token, org, ns)
    assert _place(api, theirs, held) == "H-1"

    uploads = "loom.document_uploaders"
    arriving: list[bytes] = []  # what the user uploads before the step's first page
    deleted: list[list[Any]] = []
    counted: list[list[tuple[str, str]]] = []
    delete_pages, count_originals = steps_pg._delete_pages, steps_pg._held_namespace_originals

    async def delete_after_the_upload(conn: Any, table: str, where: str, args: Any) -> int:
        if table == uploads:
            # The step has read its held scope and erased its originals.
            while arriving:
                await blobs.put(org, ns, arriving.pop(), uploader=user)
            deleted.append(list(args))
        return await delete_pages(conn, table, where, args)

    async def recorded_count(conn: Any, table: str, *given: Any) -> int:
        if table == uploads:
            # By name: the count takes more than the held originals after its scope.
            bound = inspect.signature(count_originals).bind(conn, table, *given)
            counted.append(list(bound.arguments["held_originals"]))
        return await count_originals(conn, table, *given)

    monkeypatch.setattr(steps_pg, "_delete_pages", delete_after_the_upload)
    monkeypatch.setattr(steps_pg, "_held_namespace_originals", recorded_count)

    # A first record of an original a held document names.
    twin = (user, ns, of_other[2])
    arriving.append(_bytes_of(theirs))
    await _step(org, user, "pg_document_catalog.delete")
    assert await _pg_upload_records(org) == sorted([of_other, kept, twin])
    assert await _uploads_counted(org, user) == 0
    assert counted == [sorted([(ns, kept[2]), (ns, twin[2])])]

    # A record of an original no held document names.
    late = b"Bytes the user uploads while their catalog step runs"
    unheld = (user, ns, _sha(late))
    arriving.append(late)
    await _step(org, user, "pg_document_catalog.delete")
    assert await _pg_upload_records(org) == sorted([of_other, kept, twin, unheld])
    assert await _uploads_counted(org, user) == 1
    await _step(org, user, "pg_document_catalog.delete")
    assert await _pg_upload_records(org) == sorted([of_other, kept, twin])
    assert await _uploads_counted(org, user) == 0
    assert counted == [sorted([(ns, kept[2]), (ns, twin[2])])] * 3

    # The document of the user's that no hold keeps still names its original, erased by
    # the first run, so each read finds it erasable again.
    assert [args[:2] + args[4:] for args in deleted] == [[org, user, [ns, shadow_of(ns)]]] * 3
    assert [sorted(args[3]) for args in deleted] == [
        [erased[2]],
        [erased[2]],
        sorted([erased[2], unheld[2]]),
    ]
    assert all(args[2] == [ns] * len(args[3]) for args in deleted)


async def _pg_catalog(org: str) -> list[tuple[str, str]]:
    """The org's catalog rows under the Postgres authority, the rows of
    `loom.document_catalog`: (namespace, sha256)."""
    async with stores():
        found = await pg.fetch(
            "SELECT namespace, sha256 FROM loom.document_catalog "
            "WHERE org = $1 ORDER BY namespace, sha256",
            org,
        )
    return [(str(r["namespace"]), str(r["sha256"])) for r in found]


class _HeldAndFree:
    """A namespace where one end user uploaded two documents, each with an original of
    its own, and hold H-1 keeps the first."""

    def __init__(self, url: str, mint: Any, prefix: str) -> None:
        self.org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
        self.ns, self.user = f"ehn-{tag}", f"u-{tag}"
        self.held, self.free = f"doc://held-{tag}.md", f"doc://free-{tag}.md"
        self.author = _uploader(url, mint, self.org, self.ns, self.user)
        for uri in (self.held, self.free):
            self.author.add(uri, original=_bytes_of(uri))
        self.kept = (self.ns, _sha(_bytes_of(self.held)))
        self.erased = (self.ns, _sha(_bytes_of(self.free)))
        self.api = _admin(url, mint, self.org, self.ns)
        assert _place(self.api, self.held) == "H-1"

    def records(self, *originals: tuple[str, str]) -> list[tuple[str, str, str]]:
        """The user's upload records of `originals` (namespace, sha256)."""
        return sorted((self.user, *pair) for pair in originals)

    def erase(self, scope_type: str = "namespace", scope_value: str = "") -> dict[str, Any]:
        out = self.api.ok(
            "erasure.request",
            scope_type=scope_type,
            scope_value=scope_value or self.ns,
            requester="ops",
        )
        assert out["status"] == "completed", out
        return out


async def _counted_again(org: str, scope: str | list[str]) -> dict[str, int]:
    """What a namespace scope's census counts when it is read again, in every table but
    one."""
    census = await _census(org, "namespace", scope)
    # A request of the test that ran past its latency budget files its event in the
    # namespace after the erasure: `loom.events` is the one table it lands in, and the
    # erasure's own answer carries the count of that table.
    census.pop("loom.events", None)
    return _left(census)


async def _namespace_step(org: str, ns: str, name: str) -> None:
    """The step `name` of the namespace's erasure, in this process, beside the holds as
    the saga runs it."""
    from server.erasure.app import saga_steps

    run = dict(saga_steps.NAMESPACE_STEPS)[name]
    async with stores():
        await saga_steps.beside_holds(org, "namespace", ns, lambda: run(org, ns))


@pytest.mark.slow
@pytest.mark.parametrize("scope_type", ["namespace", "namespace_list"])
async def test_under_postgres_a_namespace_erasure_beside_a_hold_deletes_the_rows_of_the_originals_it_erased(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, scope_type: str
) -> None:
    """An end user uploaded two documents and a hold keeps one. The namespace's erasure,
    alone or in a list with a namespace no hold reaches, erases the other document's
    original whole: its bytes, its catalog row and the user's upload record. The held
    original keeps all three, and the census passes. Once the hold is released the
    release leg erases the held original the same way, and the census passes again with
    no row of the namespace in either table."""
    pg.enabled() or pytest.skip("the catalog and the upload records are Postgres rows there")
    w = _HeldAndFree(control_plane_url, mint_test_token, "eraseheldns")
    originals = _ch_originals(ch_client)
    scope: str | list[str] = w.ns
    if scope_type == "namespace_list":
        beside, open_doc = f"{w.ns}-open", w.free.replace("free", "open")
        _uploader(control_plane_url, mint_test_token, w.org, beside, w.user).add(
            open_doc, original=_bytes_of(open_doc)
        )
        scope = [w.ns, beside]
        assert len(await _pg_catalog(w.org)) == 3
    else:
        assert await _pg_catalog(w.org) == sorted([w.kept, w.erased])
        assert await _pg_upload_records(w.org) == w.records(w.kept, w.erased)

    out = w.erase(scope_type, json.dumps(scope) if isinstance(scope, list) else scope)
    status = w.api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert _kept_holds(status)[0] == 1
    assert w.api.live(w.held) and not w.api.live(w.free)
    assert await originals(w.org) == [w.kept[1]]
    assert await _pg_catalog(w.org) == [w.kept]
    assert await _pg_upload_records(w.org) == w.records(w.kept)
    assert await _kept_left(out) == {}
    assert await _counted_again(w.org, scope) == {}

    _release(w.api, "H-1")
    assert await _leg(w.org, w.ns) == 1
    assert await originals(w.org) == []
    assert await _pg_catalog(w.org) == []
    assert await _pg_upload_records(w.org) == []
    assert await _counted_again(w.org, scope) == {}


async def _original_rows(org: str, sha: str) -> dict[str, list[Any]]:
    """The catalog row and the upload records of one original, whole."""
    async with stores():
        return {
            table: await pg.fetch(f"SELECT * FROM {table} WHERE org = $1 AND sha256 = $2", org, sha)
            for table in ("loom.document_catalog", "loom.document_uploaders")
        }


async def _store_rows(rows: dict[str, list[Any]]) -> None:
    """Rows `_original_rows` read, stored again as they were."""
    async with stores():
        for table, found in rows.items():
            for row in found:
                cols = list(row.keys())
                marks = ", ".join(f"${n}" for n in range(1, len(cols) + 1))
                await pg.execute(
                    f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks})", *row.values()
                )


@pytest.mark.slow
async def test_under_postgres_a_namespace_census_counts_the_rows_of_an_original_whose_bytes_are_gone(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """After a namespace's erasure beside a hold, the catalog row and the upload record
    of the original it erased are stored again, with no bytes. The census counts one row
    of each table in the held namespace, both owned by `pg_document_catalog.delete`, and
    that step run again, as a resume runs it, deletes them: the census passes, and the
    held original keeps its rows."""
    pg.enabled() or pytest.skip("the catalog and the upload records are Postgres rows there")
    from server.erasure.store import census

    w = _HeldAndFree(control_plane_url, mint_test_token, "eraseheldcen")
    rows = await _original_rows(w.org, w.erased[1])
    assert [len(found) for found in rows.values()] == [1, 1]
    out = w.erase()
    assert await _kept_left(out) == {}

    await _store_rows(rows)
    counted = await _counted_again(w.org, w.ns)
    assert counted == {"pg:loom.document_catalog": 1, "pg:loom.document_uploaders": 1}
    assert census.steps_to_reopen(counted, "namespace") == {"pg_document_catalog.delete"}

    await _namespace_step(w.org, w.ns, "pg_document_catalog.delete")
    assert await _pg_catalog(w.org) == [w.kept]
    assert await _pg_upload_records(w.org) == w.records(w.kept)
    assert await _counted_again(w.org, w.ns) == {}


@pytest.mark.slow
async def test_under_postgres_a_namespace_erasure_keeps_the_rows_of_an_original_whose_bytes_it_keeps(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A hold keeps one document of a namespace where the user also wrote a document
    twice, each time with other bytes. No head names the first bytes, so the erasure
    keeps them, and with them their catalog row and the user's upload record; the
    original the second version named goes whole, and the census passes."""
    pg.enabled() or pytest.skip("the catalog and the upload records are Postgres rows there")
    w = _HeldAndFree(control_plane_url, mint_test_token, "eraseheldkeep")
    rewritten = f"Second bytes of {w.free}".encode()
    _write_again(w.author, w.free, rewritten)
    unnamed = w.erased  # the bytes of the first version, which no head names
    assert await _pg_catalog(w.org) == sorted([w.kept, unnamed, (w.ns, _sha(rewritten))])

    out = w.erase()
    assert not w.api.live(w.free)
    assert await _ch_originals(ch_client)(w.org) == sorted([w.kept[1], unnamed[1]])
    assert await _pg_catalog(w.org) == sorted([w.kept, unnamed])
    assert await _pg_upload_records(w.org) == w.records(w.kept, unnamed)
    assert await _kept_left(out) == {}

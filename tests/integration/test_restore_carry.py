"""A restore drill under the ClickHouse authority: removals made after a backup, carried
across the restore by `loom restore-carry`.

The drill writes, deletes one memory and takes the backup's point, writes once more, and
copies one org's rows of every table the carried removals live in (the backup). After the
copy it deletes, clears, redacts, refuses a pattern, erases a user and revokes a grant.
One redacted memory's id is held by a namespace restored from its own too. The export
records those removals; the copy is put back in place of the org's rows (the restore),
which brings every removed value back; the apply issues the removals again, the first
time stopping after one tombstone, which the next apply finishes. Both commands run in
this process, the apply with its worker check off (the server under test is up, with its
workers off).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.memory.domain.labels import LabelSet
from tests.integration._erasure_counts import derived_outside, nothing_left
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_SEQUENTIAL = {"select_sequential_consistency": 1}
# The tables the backup copies: memory, the refusals and every other carried kind.
_TABLES = (
    "memory",
    "memory_versions",
    "memory_embeddings",
    "memory_refusals",
    "blacklist",
    "namespace_grants",
    "erasure_requests",
    "conversations",
)
_DELETED = "the vault code is 4417"
_PATTERN = "forbidden-phrase-carried"
_HEAD_SECRET = "the gate code is 9921"
_REWRITE = "the safe code is 5512"
# The clocks' skew the apply allows for around the point and the backup's end
# (`restore_carry.clock_skew`), cut to 5 seconds so the drills wait it out quickly.
_SKEW_S = 5


@pytest.fixture
async def store(control_plane_url: str) -> AsyncIterator[Any]:
    """This process's ClickHouse client, on the server's store, under the ClickHouse
    authority."""
    from server.core import pg
    from server.core.ch import get_client

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        if (await c.get("/v1/health")).json().get("storage_authority") != "clickhouse":
            pytest.skip("the server under test is not of the ClickHouse authority")
    assert not pg.enabled(), "the pytest process needs the ClickHouse authority too"
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        await ch.disconnect()


@pytest.fixture(autouse=True)
def _cut_skew(monkeypatch: pytest.MonkeyPatch) -> None:
    """The apply's bound on the clocks' skew, cut to `_SKEW_S`, which the erasure drills
    wait out."""
    from server.cli import restore_carry

    monkeypatch.setattr(restore_carry, "clock_skew", lambda: timedelta(seconds=_SKEW_S))


@pytest.fixture(autouse=True)
def _journalled() -> Any:
    """Every removal the apply issues in this process is written under its governed path,
    whose record goes first: the guard counts none outside one (`governance_journal`)."""
    from server.core import governance_journal

    governance_journal._BYPASS.clear()
    yield
    assert [b for b in governance_journal.bypasses() if b["kind"] == "bypass"] == []


class _Org:
    def __init__(self, url: str, mint: Any) -> None:
        self.org, self.ns = unique_org("carry"), f"rc-{uuid.uuid4().hex[:8]}"
        self.url = url
        self.headers = {
            "Authorization": "Bearer "
            + mint(org=self.org, namespaces=["*"], roles=["writer", "admin", "org_admin"])
        }

    async def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        # An erasure's mutations run as long as ClickHouse takes.
        async with httpx.AsyncClient(base_url=self.url, timeout=600) as c:
            body = {"org": self.org, "namespace": self.ns, **body}
            return await c.post(f"/v1/{op}", json=body, headers=self.headers)

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.set":
            # Its search row lands before the answer: the drills read and copy it next.
            body = {"wait_for_verdict": True, **body}
        r = await self.post(op, body)
        assert r.status_code == 200, (op, r.text)
        return r.json()

    async def set(self, user: str, key: str, value: str, agent: str = "a") -> str:
        body = {"agent": agent, "user_id": user, "memory_key": key, "value": value}
        return str(
            (await self.call("memory.set", {**body, "memory_type": "semantic"}))["memory_id"]
        )

    async def served(self, user: str, key: str, agent: str = "a") -> bool:
        body = {"agent": agent, "user_id": user, "memory_key": key}
        return bool((await self.call("memory.get", body))["found"])

    async def restore_into(self, source: str, target: str) -> None:
        """`target` restored from `source`'s snapshot: it keeps the memory ids."""
        async with httpx.AsyncClient(base_url=self.url, timeout=60) as c:
            body = {"org": self.org, "namespace": source}
            snapshot = await c.post("/v1/namespace.snapshot", json=body, headers=self.headers)
            assert snapshot.status_code == 200, snapshot.text
            body = {"org": self.org, "target_namespace": target, "payload": snapshot.json()}
            restored = await c.post("/v1/namespace.restore", json=body, headers=self.headers)
            assert restored.status_code == 200 and restored.json()["restored"], restored.text

    async def found_by_search(self, query: str) -> set[tuple[str, str]]:
        body = {"agent": "*", "user_id": "*", "query": query, "top_k": 20}
        hits = (await self.call("memory.search", body))["results"]
        return {(h["user_id"], h["memory_key"]) for h in hits}


def _proved(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    """The audit log's record of its retention changes as a deployment's reconcile passes
    left it: the first one's `seen` row at `at`, of the TTL it found, and a `landed` row
    again as it is read. Read in place of the shared store's record, which other tests'
    passes write and this one leaves as it is."""
    from server.storage import audit_retention

    async def notes(ch: Any) -> list[audit_retention.Note]:
        days = await audit_retention.installed_days(ch)
        assert days is not None
        now = await audit_retention.server_now(ch)
        return [
            audit_retention.Note(at, audit_retention.SEEN, None, days),
            audit_retention.Note(now, audit_retention.LANDED, None, days, held=days),
        ]

    monkeypatch.setattr(audit_retention, "notes", notes)


def _rows(ch_sync: Any, org: str, table: str) -> Any:
    return ch_sync.query(
        f"SELECT * FROM loom.{table} WHERE org = {{o:String}}",
        settings=_SEQUENTIAL,
        parameters={"o": org},
    )


def _count(ch_sync: Any, sql: str, org: str, **params: Any) -> int:
    rows = ch_sync.query(sql, settings=_SEQUENTIAL, parameters={"o": org, **params}).result_rows
    return int(rows[0][0])


def _put_back(ch_sync: Any, org: str, table: str, rows: list[Any], columns: Any) -> None:
    """The org's rows of `table` replaced by `rows`, as the backup read them. The raw
    client reads a `DateTime` as a naive UTC time and writes a naive one as local time:
    each is marked UTC, so the rows keep their times in any zone. A tombstone goes after
    the rows it replaced, as the store wrote it: one that keeps its row's version, as a
    chunk's keeps its `created_at`, wins only so, and the backup read them in no order. A
    second restore of the same rows is no duplicate insert to drop."""
    ch_sync.command(f"DELETE FROM loom.{table} WHERE org = {{o:String}}", parameters={"o": org})
    if rows:
        held = [[_utc(v) for v in r] for r in rows]
        if "tombstoned_at" in columns:
            at = list(columns).index("tombstoned_at")
            held.sort(key=lambda r: r[at] is not None)
        # A token of its own: a table with a deduplication window drops a block it holds
        # the hash of, whatever `insert_deduplicate` says.
        token = {"insert_deduplication_token": uuid.uuid4().hex}
        ch_sync.insert(f"loom.{table}", held, column_names=columns, settings=token)


def _utc(value: Any) -> Any:
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def test_a_restore_keeps_the_removals_made_after_the_backup(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import restore_carry
    from server.core import instances
    from server.erasure.app import saga
    from server.erasure.app.saga_steps import SESSION_STEPS, authority_steps
    from server.erasure.store import ledger as erasure_ledger
    from server.knowledge.store import connected_accounts
    from server.memory.app import handlers
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    # The server under test is up, with its workers off; other tests' workers may report.
    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    # The bound on an erasure's ledger row landing after its completion, cut to a second:
    # an erasure completed a moment before the point is one the backup holds.
    monkeypatch.setattr(restore_carry, "margin", lambda: timedelta(seconds=1))

    o = _Org(control_plane_url, mint_test_token)
    ids = {
        (user, key): await o.set(user, key, f"{key} of {user}")
        for user in ("u1", "u2")
        for key in ("k0", "k1", "k2")
    }
    await o.set("u2", "k1", f"u2 notes: {_DELETED}")
    await o.set("u2", "k3", "the cleared agent's note", agent="b")
    await o.set("u2", "k5", f"a note with the {_PATTERN} in it")  # the pattern's sweep takes it
    locked = await o.set("u2", "k6", "a note locked in the backup")
    draft = await o.call(
        "memory.set",
        {"agent": "a", "user_id": "u2", "memory_key": "k7", "value": f"a draft: {_DELETED}"},
    )
    await o.set("u2", "k7", "the draft, rewritten")  # its first version is history
    # The copy's head of k8 is the version redacted after the backup.
    k8 = {"agent": "a", "user_id": "u2", "memory_key": "k8"}
    first = await o.call("memory.set", {**k8, "value": f"the first head: {_HEAD_SECRET}"})
    # The copy's head of k9 is a version redacted after the backup whose text the store's
    # head still serves: an unpin copies it forward, and a redaction leaves the live head.
    k9 = {"agent": "a", "user_id": "u2", "memory_key": "k9"}
    pinned = await o.call("memory.pin", {**k9, "value": "a pinned note the unpin keeps"})
    # k10's first version has a copy of its text, v2, under its head: one redaction marks
    # both, and the record holds each.
    k10 = {"agent": "a", "user_id": "u2", "memory_key": "k10"}
    copied = await o.call("memory.pin", {**k10, "value": "a note the unpin copies forward"})
    assert (await o.call("memory.unpin", k10))["unpinned"]
    await o.call("memory.set", {**k10, "value": "k10 rewritten"})
    # The copy's head of k11 in a second namespace serves a version redacted after the
    # backup whose text the store's head still serves, as k9's; a namespace restored from
    # that one holds the memory id under its own k11, rewritten since.
    source, restored = f"{o.ns}-src", f"{o.ns}-copy"
    k11 = {"namespace": source, "agent": "a", "user_id": "u4", "memory_key": "k11"}
    shared = await o.call("memory.pin", {**k11, "value": "a pinned note two namespaces hold"})
    await o.restore_into(source, restored)
    k6 = {"agent": "a", "user_id": "u2", "memory_key": "k6"}
    assert (await o.call("memory.lock", {**k6, "mode": "no_delete", "reason": "hold"}))["locked"]
    await o.call("grants.create", {"subject": "carol", "role": "writer"})
    # The copy's head of k12 is older than the value its delete refused.
    await o.set("u2", "k12", "k12 as the backup holds it")
    # The copy's head of k13 is older than the value it moved with, which a delete of
    # another key refused since: the writer deleted that key alone.
    await o.set("u2", "k13", "k13 as the backup holds it")
    # Before the point: in the backup, and skipped by the apply. u3's erasure is read from
    # the copy's ledger, completed.
    await o.set("u3", "k0", "u3's note, erased before the backup")
    early = {"scope_type": "user_id", "scope_value": "u3", "purge": True, "requester": "drill"}
    assert (await o.call("erasure.request", early))["status"] == "completed"
    await o.call("memory.delete", {"agent": "a", "user_id": "u2", "memory_key": "k0"})
    # A session erasure's first receipt, which its saga wrote before a completed row that
    # failed: the recovery worker's run after the backup deletes the turns written since
    # and writes another (below).
    old_session = str(uuid.uuid4())
    session_scope = json.dumps({"namespace": o.ns, "session_id": "s-erased"}, sort_keys=True)
    completion = {
        "erasure_id": old_session,
        "scope_type": "session",
        "scope_value": session_scope,
        "requester": "drill",
    }

    def receipt(subject: dict[str, Any] = completion) -> None:
        ch_client.insert(
            "loom.audit_log",
            [
                [datetime.now(UTC), "erasure.completed", o.org, o.ns, "drill"]
                + [json.dumps(subject), subject["erasure_id"]]
            ],
            column_names=["ts", "event_type", "org", "namespace", "actor", "subject", "request_id"],
        )

    receipt()
    # Another session's saga, whose census found the session empty before the point and
    # whose receipt lands after it: the backup holds its deletes, the turn written since,
    # which it kept, and its checkpoint of every step, which the recovery worker resumes.
    kept_session = str(uuid.uuid4())
    kept_scope = json.dumps({"namespace": o.ns, "session_id": "s-kept"}, sort_keys=True)
    kept_input = saga.input_from_ledger_row(
        {"org": o.org, "scope_type": "session", "scope_value": kept_scope}
        | {"requester": "drill", "urgency": "normal"}
    )
    kept_row = saga.request_row_template(
        erasure_id=kept_session,
        input=kept_input,
        actor="drill",
        requested_at=datetime.now(UTC).replace(tzinfo=None),
        attempts=1,
        reference="",
        detail="",
    )
    every = sorted([name for name, _ in authority_steps(SESSION_STEPS)] + ["verify.residue"])
    await saga.checkpoint(
        row=kept_row, status="in_progress", steps_completed=every, current_step=len(every)
    )
    # More than the clocks' skew before the point.
    verified = datetime.now(UTC) - timedelta(seconds=6)
    kept_completion = completion | {"erasure_id": kept_session, "scope_value": kept_scope}
    kept_completion |= {"verified_at": verified.isoformat()}
    turn = [o.org, o.ns, "a", "s-kept", "m-kept", "user", "a turn after the census"]
    ch_client.insert(
        "loom.conversations",
        [[*turn, datetime.now(UTC)]],
        column_names=["org", "namespace", "agent", "thread_id", "msg_id", "role", "content", "ts"],
    )
    # Before the point less the bound and the clocks' skew.
    await asyncio.sleep(_SKEW_S + 2.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # every later write is after the point's second
    await o.set("u2", "k4", "written after the point, never deleted")
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    ended = datetime.now(UTC)

    # After the backup: every kind of removal, and an unlock the restore loses.
    await o.call("memory.delete", {"agent": "a", "user_id": "u2", "memory_key": "k1"})
    for rewrite in ("k12 rewritten after the backup", "k12 rewritten again"):
        await o.set("u2", "k12", rewrite)
        await o.call("memory.delete", {"agent": "a", "user_id": "u2", "memory_key": "k12"})
    await o.call("memory.unlock", k6)
    assert (await o.call("memory.delete", k6))["tombstoned"]
    moved_value = "k13 rewritten, then moved"
    await o.set("u2", "k13", moved_value)
    move = {"agent": "a", "user_id": "u2", "from_key": "k13", "to_key": "k14"}
    await o.call("memory.move", move | {"keep_redirect": False})
    await o.set("u2", "k14", "k14 rewritten after the move")
    await o.set("u2", "k15", moved_value)
    await o.call("memory.delete", {"agent": "a", "user_id": "u2", "memory_key": "k15"})
    scrub = {"memory_id": draft["memory_id"], "version": str(draft["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    await o.set("u2", "k8", "the head written after the backup")
    head = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", head))["redacted"]
    assert (await o.call("memory.unpin", k9))["unpinned"]
    kept = {"memory_id": pinned["memory_id"], "version": str(pinned["version"]), "reason": "r"}
    assert (await o.call("memory.redact", kept))["redacted"]
    assert "the unpin keeps" in json.dumps(await o.call("memory.get", k9))
    first_copy = {"memory_id": copied["memory_id"], "version": str(copied["version"])}
    assert (await o.call("memory.redact", first_copy | {"reason": "r"}))["redacted"]
    assert (await o.call("memory.unpin", k11))["unpinned"]
    key = {"memory_id": shared["memory_id"], "version": str(shared["version"]), "reason": "r"}
    assert (await o.call("memory.redact", key))["redacted"]
    await o.call("memory.pin", {**k11, "namespace": restored, "value": "k11 rewritten there"})
    clear = {"agent": "b", "user_id": "u2", "confirm_subject": "u2"}
    assert (await o.call("memory.clear", clear))["total"] >= 1
    pattern = {"pattern": _PATTERN, "reason": "carried", "sweep": True}
    added = await o.call("blacklist.add", pattern)
    assert added["swept"] == 1, added
    # The erasure completes past the backup's end and the clocks' skew after it, so no
    # table the backup copied holds what its scope wrote since.
    past_skew = ended.replace(microsecond=0) + timedelta(seconds=_SKEW_S + 1.1)
    await asyncio.sleep(max(0.0, (past_skew - datetime.now(UTC)).total_seconds()))
    erased = {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"}
    erasure = await o.call("erasure.request", erased)
    assert erasure["status"] == "completed", erasure
    assert (await o.call("grants.revoke", {"subject": "carol"}))["revoked"]
    # That session erased again after the backup, its rows no longer in the ledger, as
    # after the 6 days it keeps a session saga's for a reader: the audit rows of its
    # completions, as its saga writes them, are what the store holds of it.
    receipt()
    # So is the other's, its receipt landing after the pause.
    by_id = {"o": o.org, "id": kept_session}
    ch_client.command(
        "DELETE FROM loom.erasure_requests WHERE org = {o:String} AND id = {id:UUID}",
        parameters=by_id,
    )
    receipt(kept_completion)

    # The store's refusal rows and the pattern as written, to read back from the copy.
    refusals_sql = (
        "SELECT namespace, agent, user_id, session_id, scope_kind, scope_value, actor, "
        "source_class, kind, units, digest, created_at FROM loom.memory_refusals "
        "WHERE org = {o:String}"
    )
    fingerprints = set(
        ch_client.query(refusals_sql, settings=_SEQUENTIAL, parameters={"o": o.org}).result_rows
    )
    listed = (await o.call("blacklist.list", {}))["rows"]
    (written,) = [p for p in listed if p["pattern_id"] == added["pattern_id"]]
    # The reconcile pass, off under test, proved the audit log's TTL when the deployment
    # began: the record holds the session erasures from then on.
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    # Only this org's entries: the store is shared with other tests' erasures.
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    header, *entries = [json.loads(line) for line in record.read_text().splitlines()]
    # This build ran alone, writing every session erasure's audit rows strictly.
    assert datetime.fromisoformat(header["receipts_from"]) < point, header
    assert datetime.fromisoformat(header["sessions_from"]) < point, header
    kinds = [e["kind"] for e in entries]
    assert {"refusal", "memory_delete", "blacklist", "erasure", "grant_revoke"} <= set(kinds)
    (carried_session,) = [e for e in entries if e["kind"] == "erasure" and e["id"] == old_session]
    assert carried_session["scope_value"] == session_scope
    # Its last run: the point falls between its receipts.
    assert datetime.fromisoformat(carried_session["at"]) > point
    (kept,) = [e for e in entries if e["kind"] == "erasure" and e["id"] == kept_session]
    assert datetime.fromisoformat(kept["verified_at"]) < point < datetime.fromisoformat(kept["at"])
    # The user's carries the person hashes its saga pinned, which its rerun keys by: an
    # empty list, as u1 has no verified email, which is no older build's missing pin.
    (user,) = [e for e in entries if e["kind"] == "erasure" and e["id"] == erasure["erasure_id"]]
    assert user["person_hashes"] == [], user
    assert _DELETED not in record.read_text()
    # The move's tombstone of k13 keeps the hash k15's refusal holds, and is no delete.
    deleted_keys = {e["memory_key"] for e in entries if e["kind"] == "memory_delete"}
    assert "k15" in deleted_keys and "k13" not in deleted_keys, entries
    redactions = {(e["memory_id"], e["version"]): e for e in entries if e["kind"] == "redaction"}
    # The head of k11's own key serves the version's text, not the restored namespace's.
    assert redactions[(shared["memory_id"], int(shared["version"]))]["head_keeps"] == 1
    # k10's copy holds the mark of the call that named v1, which its audit row ended.
    ten = sorted(v for m, v in redactions if m == copied["memory_id"])
    assert len(ten) == 2, redactions
    ends = [redactions[(copied["memory_id"], v)]["ended_at"] for v in ten]
    assert ends[0] and ends[0] == ends[1], ends

    # The restore: the org's rows as the backup held them, every removed value back.
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    # The recovery worker would resume the checkpoint the backup holds.
    stuck = {"stale_threshold_seconds": 0, "max_attempts": 1000, "batch_size": 100_000}

    async def resumable() -> set[str]:
        return {
            str(r["id"]) for r in await erasure_ledger.list_stuck_in_progress(**stuck, ch=store)
        }

    assert kept_session in await resumable()
    assert await o.served("u2", "k1") and await o.served("u1", "k2")
    assert await o.served("u2", "k5") and await o.served("u2", "k6")
    unscrubbed = (
        "SELECT count() FROM loom.memory_versions WHERE org = {o:String} "
        "AND memory_id = {id:UUID} AND version = {v:UInt64} AND redacted_at IS NULL"
    )
    version = {"id": draft["memory_id"], "v": int(draft["version"])}
    assert _count(ch_client, unscrubbed, o.org, **version)  # the scrubbed text is back
    assert _HEAD_SECRET in json.dumps(await o.call("memory.get", k8))

    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=False, ch=store, backup_end=ended, orgs={o.org}
        )
    assert rc == 0
    dry = capsys.readouterr().out
    assert "would issue" in dry and ": issued" not in dry
    # The dry run says what the apply does: k9's copy keeps the text the store serves.
    by_id = {line.split(" at ")[0].split()[-2]: line for line in dry.splitlines() if " v" in line}
    assert by_id[pinned["memory_id"]].endswith(
        "its value kept, which the store's head still serves"
    ), dry
    assert by_id[shared["memory_id"]].endswith(
        "its value kept, which the store's head still serves"
    ), dry
    assert await o.served("u2", "k1") and await o.served("u2", "k3", agent="b")

    applied = datetime.now(UTC).replace(microsecond=0)
    retire = handlers._retire_derived

    async def stops_after_k1s_tombstone(existing: Any, **kwargs: Any) -> Any:
        if (existing.user_id, existing.memory_key) == ("u2", "k1"):
            raise RuntimeError("stopped after the tombstone")
        return await retire(existing, **kwargs)

    # The first apply stops after k1's tombstone, before the rows derived from its value.
    with monkeypatch.context() as m, pipeline_actor(cli_actor("restore-carry")):
        m.setattr(handlers, "_retire_derived", stops_after_k1s_tombstone)
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 1, out
    (stopped,) = [line for line in out.splitlines() if ": failed" in line]
    assert ids[("u2", "k1")] in stopped, out
    live_vectors = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND user_id = 'u2' AND memory_key = 'k1' AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, live_vectors, o.org)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    resumed = capsys.readouterr().out
    assert rc == 0, resumed
    (finished,) = [line for line in resumed.splitlines() if ": issued" in line]
    assert ids[("u2", "k1")] in finished, resumed
    assert finished.endswith(": issued: finished an earlier apply's tombstone"), resumed
    assert not _count(ch_client, live_vectors, o.org)
    lines = {line.split(" at ")[0].split()[-2]: line for line in out.splitlines() if " v" in line}
    assert lines[locked].endswith(": issued over the copy's lock"), out
    # k0's delete and u3's erasure are before the point: in the backup, and counted.
    assert ids[("u2", "k0")] not in lines, out
    assert ", in the copy: 1\n" in out and "earlier entries the copy holds: 0\n" not in out
    assert _PATTERN not in out

    async def removed() -> bool:
        return not (
            await o.served("u2", "k1")
            or await o.served("u2", "k3", agent="b")
            or await o.served("u1", "k2")
            or await o.served("u2", "k5")
            or await o.served("u2", "k6")
            or await o.served("u2", "k12")
        )

    await eventually(removed, description="no carried removal is served")
    assert await o.served("u2", "k4") and await o.served("u2", "k2")
    k13 = {"agent": "a", "user_id": "u2", "memory_key": "k13"}
    assert "k13 as the backup holds it" in json.dumps(await o.call("memory.get", k13))
    assert not _count(ch_client, unscrubbed, o.org, **version)
    # The redacted version, the copy's head, is scrubbed in place with its search rows.
    assert _HEAD_SECRET not in json.dumps(await o.call("memory.get", k8))
    head_sql = (
        "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} AND user_id = 'u2' "
        "AND memory_key = 'k8' AND redacted_at IS NOT NULL AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, head_sql, o.org)
    # k9's copy keeps the text the store's head serves.
    assert "the unpin keeps" in json.dumps(await o.call("memory.get", k9))
    assert lines[pinned["memory_id"]].endswith(
        "its value kept, which the store's head still serves"
    ), out
    # And so does k11's, though the namespace restored from its own rewrote the memory.
    assert "two namespaces hold" in json.dumps(await o.call("memory.get", k11))
    assert lines[shared["memory_id"]].endswith(
        "its value kept, which the store's head still serves"
    ), out
    # k10's redaction scrubs its copy in the same call: the copy's own row ends it.
    first, then = (f"{copied['memory_id']} v{v} at" for v in ten)
    assert any(first in line and line.endswith(": issued") for line in out.splitlines()), out
    assert any(
        then in line and line.endswith(": skipped: scrubbed with an earlier entry's redaction")
        for line in out.splitlines()
    ), out

    async def head_unsearched() -> bool:
        return ("u2", "k8") not in await o.found_by_search("first head")

    await eventually(head_unsearched, description="search drops the scrubbed head")
    # The swept row's tombstone keeps the sweep's marker, which a later export reads.
    swept = (
        "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} AND user_id = 'u2' "
        "AND memory_key = 'k5' AND tombstoned_at IS NOT NULL AND expire_reason = {r:String}"
    )
    assert _count(ch_client, swept, o.org, r=f"blacklist.sweep:{added['pattern_id']}")

    async def unsearched() -> bool:
        found = await o.found_by_search("vault code") | await o.found_by_search("cleared agent")
        return not found & {("u2", "k1"), ("u2", "k3")}

    await eventually(unsearched, description="search drops the carried deletes")
    # The refusal holds for the restored copy again.
    for op, body in (
        ("memory.restore", {"memory_key": "k1"}),
        ("memory.import", {"entries": [{"value": f"u2 notes: {_DELETED}"}]}),
    ):
        refused = await o.post(op, {"agent": "a", "user_id": "u2", **body})
        assert refused.status_code == 422, (op, refused.text)
        assert refused.json()["detail"]["reason"] == "forgotten", (op, refused.text)
    # The copy holds every refusal of the store: a delete's row as it was written, an
    # erasure's as its run in the copy recorded it again.
    held = set(
        ch_client.query(refusals_sql, settings=_SEQUENTIAL, parameters={"o": o.org}).result_rows
    )
    deletes = {r for r in fingerprints if r[4] == "identity"}
    assert deletes and deletes <= held, deletes - held

    def keys(rows: set[Any]) -> set[Any]:
        return {(r[4], r[5], r[2], r[8], r[9], r[10]) for r in rows}

    assert len(deletes) < len(fingerprints) and keys(fingerprints) <= keys(held)
    # The pattern under its own id and author, as written, the grant revoked.
    patterns = [p for p in (await o.call("blacklist.list", {}))["rows"] if p["pattern"] == _PATTERN]
    assert len(patterns) == 1, patterns
    fields = ("pattern_id", "pattern", "pattern_type", "scope", "reason", "created_by")
    assert {c: patterns[0][c] for c in fields} == {c: written[c] for c in fields}
    grants = (await o.call("grants.list", {}))["rows"]
    assert all(g["subject"] != "carol" or g.get("revoked_at") for g in grants), grants
    # The erasure ran again under its own id: the receipt its requester holds is a
    # census of the restored copy.
    rerun = [line for line in out.splitlines() if f" erasure {erasure['erasure_id']} " in line]
    assert len(rerun) == 1 and rerun[0].endswith(": issued, residue 0"), out
    # The session's saga ran again in the copy under its own id.
    (session_rerun,) = [line for line in out.splitlines() if f" erasure {old_session} " in line]
    assert session_rerun.endswith(": issued, residue 0"), out
    # The other ran no step: the copy keeps the turn written after its census, and reads
    # it completed, so the recovery worker resumes nothing that would count the turn.
    (unrun,) = [line for line in out.splitlines() if f" erasure {kept_session} " in line]
    assert unrun.endswith(f": issued, {restore_carry._UNRUN}"), out
    kept_turn = (
        "SELECT count() FROM loom.conversations WHERE org = {o:String} "
        "AND thread_id = 's-kept' AND msg_id = 'm-kept'"
    )
    assert _count(ch_client, kept_turn, o.org) == 1
    assert kept_session not in await resumable()
    kept_status = await o.call("erasure.status", {"erasure_id": kept_session})
    assert kept_status["status"] == "completed", kept_status
    # The ledger's `DateTime` keeps the census's second.
    census = datetime.fromisoformat(kept_status["verified_at"])
    assert census.replace(tzinfo=census.tzinfo or UTC) == verified.replace(microsecond=0)
    status = await o.call("erasure.status", {"erasure_id": erasure["erasure_id"]})
    assert status["status"] == "completed", status
    assert nothing_left(ch_client, erasure["erasure_id"])
    verified = datetime.fromisoformat(status["verified_at"])
    assert (verified if verified.tzinfo else verified.replace(tzinfo=UTC)) >= applied, status
    assert not _count(
        ch_client,
        "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} AND user_id = 'u1'",
        o.org,
    )

    # Every step reads the copy first: another run issues nothing.
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    again = capsys.readouterr().out
    assert rc == 0 and ": issued" not in again, again
    # A record of the applied copy holds the delete of k12, whose tombstone keeps the
    # value of the older head the apply tombstoned, at the version of the store's last
    # delete of it, below the tombstone's own: another restore whose head is a rewrite
    # made after that delete keeps it, and one whose head is the first rewrite does not.
    later = tmp_path / "later.jsonl"
    assert await restore_carry.export(store, later, orgs={o.org}) == 0
    carried = [json.loads(line) for line in later.read_text().splitlines()[1:]]
    # The session the apply completed with no step keeps the store's census time.
    (kept_again,) = [e for e in carried if e["kind"] == "erasure" and e["id"] == kept_session]
    assert kept_again["verified_at"] == kept["verified_at"], (kept_again, kept)

    def deletes_of_k12(lines: list[dict[str, Any]]) -> set[int]:
        return {
            int(e["version"])
            for e in lines
            if e["kind"] == "memory_delete" and e["memory_key"] == "k12"
        }

    assert len(deletes_of_k12(entries)) == 2, entries
    assert deletes_of_k12(carried) == {max(deletes_of_k12(entries))}
    head_sql = "SELECT max(version) FROM loom.memory WHERE org = {o:String} AND memory_key = 'k12'"
    assert _count(ch_client, head_sql, o.org) > max(deletes_of_k12(entries))

    # A process of a build from the session scope's migration to the receipts' that beat
    # since the point: a session erasure it ran may have neither audit row, so the point is
    # refused.
    # Its beat, now on the server's clock, is read beside the store's in this process alone:
    # a row of loom.instances is every org's, and another test's export would refuse too.
    beats = "FROM loom.instances WHERE"
    assert restore_carry._BEST_EFFORT_BEAT.count(beats) == 1
    older = (
        "FROM (SELECT heartbeat_at, schema_version FROM loom.instances UNION ALL "
        "SELECT now64(3), toUInt32({receipts:UInt32} - 1)) WHERE"
    )
    planted = restore_carry._BEST_EFFORT_BEAT.replace(beats, older)
    monkeypatch.setattr(restore_carry, "_BEST_EFFORT_BEAT", planted)
    mixed = tmp_path / "mixed.jsonl"
    assert await restore_carry.export(store, mixed, orgs={o.org}) == 2
    assert "--older-commands-stopped" in capsys.readouterr().err
    stopped = point - timedelta(days=1)  # its commands stopped before its servers
    carried = await restore_carry.export(store, mixed, orgs={o.org}, commands_stopped=stopped)
    assert carried == 0
    since = json.loads(mixed.read_text().splitlines()[0])["receipts_from"]
    assert datetime.fromisoformat(since) > point
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            mixed, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    assert rc == 2
    err = capsys.readouterr().err
    assert "older than the last run of a build that wrote a" in err, err


@pytest.mark.parametrize(
    "tied",
    [
        "after the backup",
        "before the backup",
        "before the backup, untied since",
        "before the backup, replaced since",
    ],
)
async def test_a_user_erasure_is_carried_where_the_copy_ties_every_spelling_its_saga_keyed(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tied: str,
) -> None:
    """A user saga's steps and census read the user's spellings from the directory, and
    the saga pins their hashes. A miss filed under an email before the backup, the email
    tied to a login handle by the link that verifies it, and an erasure by that handle
    after the backup: the store's saga finds the email's miss through the tie and deletes
    it. The record's line carries the spellings' hashes, the email's person hash and no
    spelling. Tied after the backup, the copy's directory ties the handle to no email: a run
    there would leave the miss and count none, so the entry is not carried, its line counts
    the spelling and names none, and the miss stays for the operator. Tied before it, the
    copy's directory ties both, and the apply's rerun deletes the miss. Tied before it and
    unlinked before the erasure, the store's saga leaves the miss, which the copy's
    directory would have a run there delete: the entry is not carried, and the miss stays.
    So too where another verified email took its place in the account since. Once the copy's
    directory takes the store's change, the apply run again carries the erasure and leaves
    the miss."""
    from server.auth import sso_links
    from server.cli import restore_carry
    from server.core import instances
    from server.erasure.domain.person_hash import person_hash
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from tests.integration._resources import seed_namespaces

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    monkeypatch.setattr(restore_carry, "margin", lambda: timedelta(seconds=1))

    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    handle, email, other = f"ana-{tag}", f"ana-{tag}@acme.test", f"ana-{tag}@new.test"
    written = datetime.now(UTC).replace(microsecond=0)
    late, replaced = tied == "after the backup", tied.endswith("replaced since")
    untied = replaced or tied.endswith("untied since")
    # A password account under the handle, its email verified or not yet.
    account = _account(o.org, handle, email, written)
    home = [(o.org, str(account["namespace"]))]
    seed_namespaces(ch_client, [account])
    if not late:
        await sso_links.link(email, home, "operator:drill")
    miss = {"org": o.org, "namespace": o.ns, "asker": email, "normalized": "where is the runbook"}
    ch_client.insert("loom.search_misses", [list(miss.values())], column_names=list(miss))
    misses = "SELECT count() FROM loom.search_misses WHERE org = {o:String} AND asker = {a:String}"
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)
    tables = ("namespaces", "sso_links", "search_misses", "erasure_requests")
    backup = {t: _rows(ch_client, o.org, t) for t in tables}
    ended = datetime.now(UTC)

    async def changed(after: int) -> None:
        """The account's email verified, unlinked, or replaced by another verified one in a
        row `after` seconds after the account's first."""
        if replaced:
            since = {"contact_email": other, "updated_at": written + timedelta(seconds=after)}
            seed_namespaces(ch_client, [account | since])
        change = sso_links.unlink if untied and not replaced else sso_links.link
        await change(other if replaced else email, home, "operator:drill")

    # After the backup: the email's change, then the erasure by the handle, past the
    # backup's end and the clocks' skew after it.
    if late or untied:
        await changed(1)
    past_skew = ended.replace(microsecond=0) + timedelta(seconds=_SKEW_S + 1.1)
    await asyncio.sleep(max(0.0, (past_skew - datetime.now(UTC)).total_seconds()))
    erased = {"scope_type": "user_id", "scope_value": handle, "purge": True, "requester": "drill"}
    erasure = await o.call("erasure.request", erased)
    assert erasure["status"] == "completed", erasure
    assert _count(ch_client, misses, o.org, a=email) == (1 if untied else 0)

    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    entries = [json.loads(line) for line in record.read_text().splitlines()[1:]]
    (line,) = [e for e in entries if e["kind"] == "erasure" and e["id"] == erasure["erasure_id"]]
    verified = [other] if replaced else [] if untied else [email]
    spelled = sorted(person_hash(o.org, "form", s) for s in (handle, *verified))
    people = [person_hash(o.org, "email", s) for s in verified]
    assert (line["spelling_hashes"], line["person_hashes"]) == (spelled, people), line
    assert line["naming_hashes"] == spelled, line
    assert email not in record.read_text()

    # The restore: the account, its link and the miss as the backup held them.
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, misses, o.org, a=email) == 1

    async def applied() -> tuple[int, str, str, int]:
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        (line,) = [x for x in out.splitlines() if f" erasure {erasure['erasure_id']} " in x]
        return rc, out, line, _count(ch_client, misses, o.org, a=email)

    rc, out, rerun, left = await applied()
    held = "SELECT count() FROM loom.erasure_requests WHERE org = {o:String} AND id = {id:UUID}"
    rows_of_it = _count(ch_client, held, o.org, id=erasure["erasure_id"])
    if late or untied:
        # No step ran and nothing of it was written: the miss stays for the operator.
        assert (rc, left, rows_of_it) == (3, 1, 0), out
        missing = "the copy's directory does not tie to the user 1 of the "
        extra = "the copy's directory ties to the user spellings the store's did not when "
        assert (missing in rerun, extra in rerun) == (late or replaced, untied), rerun
        assert ": not carried: the copy's directory " in rerun, rerun
        assert restore_carry.SPELLINGS_DOC in rerun, rerun
        assert email not in out and handle not in out, out
        if late:
            # A request for the user alone misses the email's rows here: the guide sends one
            # with the email as its user id too, which needs an entity key to key it by.
            again = await o.call("erasure.request", erased)
            assert again["status"] == "completed", again
            assert _count(ch_client, misses, o.org, a=email) == 1
        if untied:
            await changed(2)
            rc, out, rerun, left = await applied()
            assert (rc, rerun.endswith(": issued, residue 0"), left) == (0, True, 1), out
        return
    assert (rc, rerun.endswith(": issued, residue 0"), left) == (0, True, 0), out
    status = await o.call("erasure.status", {"erasure_id": erasure["erasure_id"]})
    assert status["status"] == "completed", status
    assert nothing_left(ch_client, erasure["erasure_id"])


def _account(org: str, handle: str, email: str, written: datetime) -> dict[str, Any]:
    """A password account's directory row, under `handle`, which names `email`."""
    return {
        "org": org,
        "namespace": f"home-{handle}",
        "owner_email": handle,
        "contact_email": email,
        "password_hash": "a-password-hash",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": written,
        "updated_at": written,
    }


@pytest.mark.parametrize("held", ["since the backup", "until after the backup"])
async def test_a_user_erasure_is_not_carried_where_an_account_holds_its_id_in_one_directory(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    held: str,
) -> None:
    """A user id is an email, and another person holds an alias at it. An erasure of the
    user takes that alias when the email is an account's login handle, and leaves it when no
    account holds it, while the id is the user's one spelling either way. Where the account
    was made between the backup and the erasure, the store deleted the alias, and a run in
    the copy would leave it; where its login was released between them, the store kept it,
    and a run in the copy would delete it. Neither is carried, dry run included, and the
    alias stays as the backup held it. Once the copy's account is as the store's was, the
    apply run again carries the erasure: the alias goes, or stays."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from tests.integration._resources import seed_namespaces

    _quiet_workers(monkeypatch)
    monkeypatch.setattr(restore_carry, "margin", lambda: timedelta(seconds=1))
    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    email, since = f"ana-{tag}@acme.test", held == "since the backup"
    written = datetime.now(UTC).replace(microsecond=0)
    account = _account(o.org, email, "", written) | {"namespace": f"home-{tag}"}
    if not since:
        seed_namespaces(ch_client, [account])
    alias = {"org": o.org, "person": f"dave-{tag}", "address": email, "origin": "admin"}
    alias |= {"state": "verified", "entered_by": "admin", "version": 1}
    ch_client.insert("loom.person_aliases", [list(alias.values())], column_names=list(alias))
    aliases = (
        "SELECT count() FROM loom.person_aliases WHERE org = {o:String} AND address = {a:String}"
    )
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)
    tables = ("namespaces", "person_aliases", "erasure_requests")
    backup = {t: _rows(ch_client, o.org, t) for t in tables}
    ended = datetime.now(UTC)

    def changed(after: int) -> None:
        """The account made, or its login released, by a row `after` seconds after its
        first."""
        login = {"owner_email": email if since else ""}
        row = account | login | {"updated_at": written + timedelta(seconds=after)}
        seed_namespaces(ch_client, [row])

    changed(1)
    past_skew = ended.replace(microsecond=0) + timedelta(seconds=_SKEW_S + 1.1)
    await asyncio.sleep(max(0.0, (past_skew - datetime.now(UTC)).total_seconds()))
    erased = {"scope_type": "user_id", "scope_value": email, "purge": True, "requester": "drill"}
    erasure = await o.call("erasure.request", erased)
    assert erasure["status"] == "completed", erasure
    assert _count(ch_client, aliases, o.org, a=email) == (0 if since else 1)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)

    async def applied(apply: bool) -> tuple[int, str]:
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        (line,) = [x for x in out.splitlines() if f" erasure {erasure['erasure_id']} " in x]
        return rc, line

    why = "does not hold 1 of the user's addresses" if since else "holds addresses of the user"
    for apply in (False, True):
        rc, line = await applied(apply)
        assert rc == 3 and f": not carried: the copy's directory {why}" in line, line
        assert restore_carry.SPELLINGS_DOC in line and email not in line, line
        assert _count(ch_client, aliases, o.org, a=email) == 1
    changed(2)
    rc, line = await applied(True)
    assert rc == 0 and line.endswith(": issued, residue 0"), line
    assert _count(ch_client, aliases, o.org, a=email) == (0 if since else 1)


async def test_a_grant_the_store_kept_under_another_spelling_stays(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A linked account holds a grant under its handle and one under its email. After the
    backup the account was unlinked, and the grant under the email alone revoked, which the
    account's no longer was. The copy ties the two again, where a `grants.revoke` of the
    email takes both: the apply ends the row the record names, and the handle keeps its own."""
    from server.auth import sso_links
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from tests.integration._resources import seed_namespaces

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    handle, email = f"ana-{tag}", f"ana-{tag}@acme.test"
    account = _account(o.org, handle, email, datetime.now(UTC).replace(microsecond=0))
    home = [(o.org, str(account["namespace"]))]
    seed_namespaces(ch_client, [account])
    for subject in (handle, email):  # before the link: a later grant is the handle's
        await o.call("grants.create", {"subject": subject, "role": "writer"})
    await sso_links.link(email, home, "operator:drill")
    live = (
        "SELECT arraySort(groupArray(subject)) FROM loom.namespace_grants FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND revoked_at IS NULL"
    )

    def held() -> list[str]:
        params = {"o": o.org, "n": o.ns}
        rows = ch_client.query(live, settings=_SEQUENTIAL, parameters=params).result_rows
        return [s for s in rows[0][0] if s in (handle, email)]

    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)
    backup = {t: _rows(ch_client, o.org, t) for t in ("namespaces", "sso_links", *_TABLES)}
    ended = datetime.now(UTC)
    await sso_links.unlink(email, home, "operator:drill")
    assert (await o.call("grants.revoke", {"subject": email}))["revoked"]
    assert held() == [handle]
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert held() == [handle, email]
    for apply, status in (
        (False, "would issue"),
        (True, "issued"),
        (True, "skipped: no live grant in the copy"),
    ):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        lines = [x for x in out.splitlines() if x.startswith("  grant_revoke ")]
        assert [x.split(": ", 1)[1] for x in lines] == [status], out
        assert held() == ([handle] if apply else [handle, email]), out


async def test_a_carried_namespace_erasure_takes_the_rows_other_namespaces_hold_labelled_with_it(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace holds in its shadow a row built from another namespace, labelled with
    its name. An erasure of that other namespace after the backup deletes the row too, by
    the plan its request made. The restored copy holds the row again: the record's line
    carries the plan, and the apply's rerun deletes the row and leaves the key's own row,
    which carries no label."""
    from server.cli import restore_carry
    from server.core import instances, naming
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    monkeypatch.setattr(restore_carry, "margin", lambda: timedelta(seconds=1))
    o = _Org(control_plane_url, mint_test_token)
    key, source, shadow = f"built-{uuid.uuid4().hex[:8]}", f"{o.ns}-source", naming.shadow_of(o.ns)
    await o.set("u", key, "the shared plan")
    _also_in_shadow(ch_client, o.org, o.ns, key, step=1, label_set_id=7)
    label = {"org": o.org, "namespace": shadow, "label_set_id": 7}
    label["input_namespaces"] = [f"{source}#0"]
    ch_client.insert("loom.label_sets", [list(label.values())], column_names=list(label))
    assert _live_names(ch_client, o.org, key) == [o.ns, shadow]
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)
    tables = (*_TABLES, "label_sets", "namespace_incarnations")
    backup = {t: _rows(ch_client, o.org, t) for t in tables}
    ended = datetime.now(UTC)

    past_skew = ended.replace(microsecond=0) + timedelta(seconds=_SKEW_S + 1.1)
    await asyncio.sleep(max(0.0, (past_skew - datetime.now(UTC)).total_seconds()))
    erased = {"scope_type": "namespace", "scope_value": source, "requester": "drill"}
    erasure = await o.call("erasure.request", erased)
    assert erasure["status"] == "completed", erasure
    assert _live_names(ch_client, o.org, key) == [o.ns]

    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    entries = [json.loads(line) for line in record.read_text().splitlines()[1:]]
    (line,) = [e for e in entries if e["kind"] == "erasure"]
    assert (line["id"], line["label_reach"]) == (erasure["erasure_id"], "org"), line

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _live_names(ch_client, o.org, key) == [o.ns, shadow]
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _live_names(ch_client, o.org, key) == [o.ns], out
    status = await o.call("erasure.status", {"erasure_id": erasure["erasure_id"]})
    assert status["status"] == "completed", status
    assert derived_outside(ch_client, erasure["erasure_id"]) == 0


@pytest.mark.parametrize("fails", ["nothing", "completed_row", "receipt"])
async def test_a_backup_between_a_session_census_and_its_receipt_keeps_the_turn_after_it(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fails: str,
) -> None:
    """A session saga run here pauses after its census found the session empty and
    before its receipt (`webhooks.announce_erasure`). A turn lands, and the backup is
    taken more than the clocks' skew later; the receipt lands after it, and the ledger
    drops the saga's rows. The apply runs no step: the copy keeps the turn, holds the
    deleted one deleted and reads the erasure completed, so the recovery worker resumes
    no checkpoint. When the apply's receipt, or its completed row, fails, the apply fails
    the entry and the copy keeps the apply's checkpoint of every step, whose census would
    count the turn: the recovery worker's run of it runs no step and writes the receipt
    and the completed row, and while the receipt fails, writes nothing and leaves the
    checkpoint to its next pass."""
    from server.cli import restore_carry
    from server.core import instances
    from server.core.errors import BackendUnavailableError
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.erasure.store import ledger as erasure_ledger
    from server.erasure.workers import recovery
    from server.knowledge.store import connected_accounts
    from server.memory.app import webhooks
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.observability import audit

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    columns = ["org", "namespace", "agent", "thread_id", "msg_id", "role", "content", "ts"]

    def turn(msg_id: str) -> None:
        row = [o.org, o.ns, "a", "s-paused", msg_id, "user", f"turn {msg_id}", datetime.now(UTC)]
        ch_client.insert("loom.conversations", [row], column_names=columns)

    turn("m-before")
    taken: dict[str, Any] = {}
    announce = webhooks.announce_erasure

    async def paused(*args: Any, **kwargs: Any) -> Any:
        turn("m-after")
        await asyncio.sleep(_SKEW_S + 1.1)
        taken["point"] = datetime.now(UTC).replace(microsecond=0)
        await asyncio.sleep(1.1)  # the backup starts after the point's second
        taken["backup"] = {t: _rows(ch_client, o.org, t) for t in _TABLES}
        taken["ended"] = datetime.now(UTC)
        return await announce(*args, **kwargs)

    monkeypatch.setattr(webhooks, "announce_erasure", paused)
    scope = json.dumps({"namespace": o.ns, "session_id": "s-paused"}, sort_keys=True)
    request = ErasureRequestInput(
        org=o.org, scope_type="session", scope_value=scope, requester="drill"
    )
    input_obj, row, erasure_id, now = await saga.begin_erasure(request)
    async with saga.saga_session():
        out = await saga.run_saga(
            input=input_obj,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
            started=True,
        )
    assert out.status == "completed" and "backup" in taken, out
    point, backup, ended = taken["point"], taken["backup"], taken["ended"]
    # As 6 days on: the ledger no longer holds the saga's rows, its receipt does.
    ch_client.command(
        "DELETE FROM loom.erasure_requests WHERE org = {o:String} AND id = {id:UUID}",
        parameters={"o": o.org, "id": erasure_id},
    )
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    entries = [json.loads(line) for line in record.read_text().splitlines()[1:]]
    (carried,) = [e for e in entries if e["kind"] == "erasure" and e["id"] == erasure_id]
    assert datetime.fromisoformat(carried["at"]) > point, carried
    census = datetime.fromisoformat(carried["verified_at"])
    assert census < point - timedelta(seconds=_SKEW_S), carried

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    stuck = {"stale_threshold_seconds": 0, "max_attempts": 1000, "batch_size": 100_000}

    async def resumable() -> set[str]:
        return {
            str(r["id"]) for r in await erasure_ledger.list_stuck_in_progress(**stuck, ch=store)
        }

    # The backup holds the saga's checkpoint of every step, which the worker would resume.
    assert erasure_id in await resumable()
    insert, strict = erasure_ledger.insert_request_checkpoint, audit.emit_strict

    async def completed_row_fails(ck: Any) -> None:
        if ck["status"] == "completed" and ck["id"] == erasure_id:
            raise BackendUnavailableError("erasure ledger unavailable")
        await insert(ck)

    async def receipt_fails(event_type: str, **kw: Any) -> Any:
        if event_type == "erasure.completed" and kw.get("request_id") == erasure_id:
            raise BackendUnavailableError("audit log unavailable")
        return await strict(event_type, **kw)

    if fails == "completed_row":
        monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", completed_row_fails)
    elif fails == "receipt":
        monkeypatch.setattr(audit, "emit_strict", receipt_fails)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    applied = capsys.readouterr().out
    (line,) = [x for x in applied.splitlines() if f" erasure {erasure_id} " in x]
    if fails == "nothing":
        assert rc == 0, applied
        assert line.endswith(f": issued, {restore_carry._UNRUN}"), applied
    else:
        assert rc == 1 and ": failed: " in line, applied
        monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", insert)
        await asyncio.sleep(1.1)  # the apply's checkpoint, a whole second old
        # Two passes while the receipt fails: a census would find the kept turn, and the
        # pass after it would delete the turn.
        for n in range(3 if fails == "receipt" else 1):
            if n == 2:
                monkeypatch.setattr(audit, "emit_strict", strict)
            left = await erasure_ledger.list_stuck_in_progress(**stuck, ch=store)
            (checkpoint,) = [r for r in left if str(r["id"]) == erasure_id]
            assert checkpoint["residue"] in ("", "{}"), checkpoint  # no census counted the turn
            result = recovery.RecoveryResult()
            async with saga.saga_session():
                await recovery._resume_one(
                    row=checkpoint, cfg=recovery.RecoveryConfig(), result=result
                )
            assert not result.errors, result
        # With no step: a run of them would fail on the kept turn its census counts, and the
        # next would delete it.
        assert result.completed == 1, result
    turns = (
        "SELECT msg_id FROM loom.conversations WHERE org = {o:String} "
        "AND thread_id = 's-paused' ORDER BY msg_id"
    )
    held = ch_client.query(turns, parameters={"o": o.org}, settings=_SEQUENTIAL).result_rows
    assert [r[0] for r in held] == ["m-after"]
    assert erasure_id not in await resumable()


async def test_a_session_run_after_the_backup_runs_again_over_an_earlier_completion(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session saga completes, a turn lands, and the backup is taken. A run of the saga
    again after it, as the recovery worker's resume of a row it listed before the
    completion, deletes the turn: its census is later than the point by more than the
    clocks' skew. The copy reads the saga completed before the point and holds the turn,
    so the apply runs every step, which deletes it. Applied again, the record issues
    nothing, and a turn written to the copy since stays. While the backup may have run,
    from the skew before the point to the skew after its end, no clock tells the turn from
    one written after that census: with a point within the skew of the census, or a
    backup that ran until it, the apply runs no step and exits 3 while the copy holds it."""
    from server.cli import restore_carry
    from server.core import instances
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    columns = ["org", "namespace", "agent", "thread_id", "msg_id", "role", "content", "ts"]

    def turn(msg_id: str) -> None:
        row = [o.org, o.ns, "a", "s-rerun", msg_id, "user", f"turn {msg_id}", datetime.now(UTC)]
        ch_client.insert("loom.conversations", [row], column_names=columns)

    def turns() -> list[str]:
        sql = (
            "SELECT msg_id FROM loom.conversations WHERE org = {o:String} "
            "AND thread_id = 's-rerun' ORDER BY msg_id"
        )
        rows = ch_client.query(sql, parameters={"o": o.org}, settings=_SEQUENTIAL).result_rows
        return [r[0] for r in rows]

    scope = json.dumps({"namespace": o.ns, "session_id": "s-rerun"}, sort_keys=True)
    request = ErasureRequestInput(
        org=o.org, scope_type="session", scope_value=scope, requester="drill"
    )
    input_obj, row, erasure_id, now = await saga.begin_erasure(request)

    async def run(*, started: bool) -> None:
        async with saga.saga_session():
            out = await saga.run_saga(
                input=input_obj,
                row=row,
                erasure_id=erasure_id,
                requested_at=now,
                previously_completed=set(),
                started=started,
            )
        assert out.status == "completed", out

    turn("m-before")
    await run(started=True)
    turn("m-between")
    await asyncio.sleep(1.1)  # the completed row's second is before the point's
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    ended = datetime.now(UTC)
    await asyncio.sleep(_SKEW_S + 1.1)  # the run's census is past the backup's skew
    await run(started=False)
    assert turns() == []
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    entries = [json.loads(line) for line in record.read_text().splitlines()[1:]]
    (carried,) = [e for e in entries if e["kind"] == "erasure" and e["id"] == erasure_id]
    census = datetime.fromisoformat(carried["verified_at"])
    # Past the skew after the backup's end, to the second.
    assert census >= ended.replace(microsecond=0) + timedelta(seconds=_SKEW_S + 1), carried

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert turns() == ["m-between"]

    async def applied(at: datetime, rc: int = 0, end: datetime = ended) -> str:
        with pipeline_actor(cli_actor("restore-carry")):
            carried = restore_carry.apply_record(
                record, at, apply=True, ch=store, backup_end=max(at, end), orgs={o.org}
            )
            assert await carried == rc
        out = capsys.readouterr().out
        (line,) = [x for x in out.splitlines() if f" erasure {erasure_id} " in x]
        return line

    # A point within the skew of the census, still after the first run: the copy's census
    # counts the turn, which no step deletes.
    near = census.replace(microsecond=0) - timedelta(seconds=2)
    assert ": not carried: its last run, from its start" in await applied(near, rc=3)
    assert turns() == ["m-between"]
    # A backup that ran until the census.
    assert ": not carried: its last run, from its start" in await applied(point, rc=3, end=census)
    assert turns() == ["m-between"]
    assert ": issued, residue 0" in await applied(point)
    assert turns() == []
    turn("m-copy")
    assert (await applied(point)).endswith(": skipped: completed in the copy by an earlier apply")
    assert turns() == ["m-copy"]


@pytest.mark.parametrize("redacted", [False, True])
@pytest.mark.parametrize(
    ("memory_type", "value"),
    [
        ("semantic", {"z": None, "a": 1}),
        (
            "procedural",
            {"situation": "a deploy", "steps": ["build", "ship", "check"], "owner": None},
        ),
    ],
)
async def test_a_delete_of_a_value_stored_with_a_null_field_is_carried(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    memory_type: str,
    value: dict[str, Any],
    redacted: bool,
) -> None:
    """A value with a null field is stored with the hash of the value sent, and served
    without the field: the delete's refusal holds the hash of the served value. The
    export matches the tombstone by the value it serves, proved by the delete's call,
    and the apply deletes the copy's row. A redaction of the value after the delete
    scrubs the tombstone too, which then serves no value to match: the call whose row
    names the tombstone proves it."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"nulls-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    written = await o.call("memory.set", {**k, "value": value, "memory_type": memory_type})
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    assert (await o.call("memory.delete", k))["tombstoned"]
    if redacted:
        scrub = {"memory_id": written["memory_id"], "version": str(written["version"])}
        assert (await o.call("memory.redact", {**scrub, "reason": "leak"}))["redacted"]
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    kinds = [json.loads(x).get("kind") for x in record.read_text().splitlines()]
    assert kinds.count("memory_delete") == 1, kinds

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert await o.served("u", key)
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        statuses.append(line.split(": ", 1)[1])
        assert await o.served("u", key) is not apply, out
    assert statuses == ["would issue", "issued", "skipped: deleted in the copy"]


async def test_a_delete_of_a_memory_a_person_protects_is_carried(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete of a memory a person pinned, in a namespace whose `memory_protection` lets
    only a person's own call change it, is carried: the store admitted it, a person's own
    call or one before the rule, and the record proves it. The apply is a command, no
    person's call, which a server that requires sign-in judges by the rule; it deletes the
    copy's head as the store did."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain import protection
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store import protection_gate
    from tests.integration._resources import protect_from_agents

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"pinned-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    body = {**k, "value": "Refunds take five days.", "memory_type": "semantic", "pinned": True}
    await o.call("memory.set", body)
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    assert (await o.call("memory.delete", k))["tombstoned"]
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    protect_from_agents(ch_client, o.org, o.ns)
    [head] = _rows(ch_client, o.org, "memory").named_results()
    assert protection.is_protected(head), head
    # A server that requires sign-in, where no command is a person's own call.
    monkeypatch.setattr(protection_gate, "judges", lambda: not protection.exempt_now())
    statuses = []
    for apply in (False, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        statuses.append(line.split(": ", 1)[1])
        assert await o.served("u", key) is not apply, out
    assert statuses == ["would issue", "issued"]


async def test_a_carried_delete_judges_a_protected_summary_of_its_key_by_the_rule(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summary a person pinned, built from the carried key alone, is judged by the copy's
    rule: the apply, no person's own call, flags it `conflicted` and leaves it, as the rule
    leaves it from an agent's delete. The store's delete here was a person's own, which
    removed it; the record cannot tell the two apart, so the copy keeps it for a person."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain import protection
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store import protection_gate
    from tests.integration._resources import protect_from_agents

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key, summary = f"source-{uuid.uuid4().hex[:8]}", f"summary-{uuid.uuid4().hex[:8]}"
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    source_id = await o.set("u", key, "Refunds take five days.")
    built = {"tags": ["consolidated", f"src:{key}"], "pinned": True, "memory_type": "semantic"}
    k = {"agent": "a", "user_id": "u", "memory_key": summary}
    written = await o.call("memory.set", {**k, "value": "Refunds settle within a week.", **built})
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    assert (await o.call("memory.delete", {**k, "memory_key": key}))["tombstoned"]
    assert not await o.served("u", summary)
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    protect_from_agents(ch_client, o.org, o.ns)
    # A server that requires sign-in, where no command is a person's own call.
    monkeypatch.setattr(protection_gate, "judges", lambda: not protection.exempt_now())
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert not await o.served("u", key), out
    entry = f"memory_delete {o.org}/{o.ns} "
    (line,) = [x for x in out.splitlines() if f"{entry}{source_id} " in x]
    assert line.endswith(": issued"), out
    head = await o.call("memory.get", k)
    assert head["found"] and head["status"] == "conflicted", (head, out)
    assert head["memory_id"] == written["memory_id"], head


@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("another_source", [False, True])
@pytest.mark.parametrize("held", ["alone", "flagged", "beside a kept shadow", "beside a taken one"])
async def test_a_backup_between_a_delete_and_its_judgement_leaves_no_summary_of_the_text(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    held: str,
    another_source: bool,
    rewritten: bool,
) -> None:
    """A delete writes the key's tombstone, then judges the summaries built from it. A
    backup that copied loom.memory between the two holds the tombstone and the summary
    live, with the deleted text. The dry run counts it and leaves it, and the apply judges
    it as the delete did: gone when it had no other source, else flagged for review. So too
    where the key was written again before the copy: a write made since the delete is no
    source of the summary. And so where an earlier delete of the key had flagged the
    summary: its tag is no mark of this one's judgement. An older version of the key under
    the namespace's derived shadow, which a memory.delete_version of the target's keeps, is
    a source still, so the summary is flagged; one a memory.delete takes with the target's,
    which the copy still holds live, is none. A second apply has nothing left to issue."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    key, other, summary = f"source-{tag}", f"other-{tag}", f"summary-{tag}"
    source_id = await o.set("u", key, _DELETED)
    shadow, kept = held.startswith("beside"), held == "beside a kept shadow"
    if shadow:
        _also_in_shadow(ch_client, o.org, o.ns, key, step=-1)
    await o.set("u", other, "the vault is on the third floor")
    tags = ["consolidated", f"src:{key}", *([f"src:{other}"] if another_source else [])]
    tags += [f"stale-source:{key}"] if held == "flagged" else []
    k = {"agent": "a", "user_id": "u", "memory_key": summary}
    text = f"The vault, on the third floor: {_DELETED}."
    await o.call("memory.set", {**k, "value": text, "tags": tags, "memory_type": "semantic"})
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    source = {**k, "memory_key": key}
    if kept:
        version = (await o.call("memory.get", source))["version"]
        gone = await o.call("memory.delete_version", {**source, "version": str(version)})
    else:
        gone = await o.call("memory.delete", source)
    assert gone["tombstoned"]
    if rewritten:
        await o.set("u", key, "the vault code is with the front desk")
    # What loom.memory held between the two: the summary as it was, beside every row of
    # the key.
    columns = backup["memory"].column_names
    at = columns.index("memory_key")
    since = _rows(ch_client, o.org, "memory").result_rows
    name = columns.index("namespace")
    memory = [r for r in backup["memory"].result_rows if (r[name], r[at]) != (o.ns, key)]
    memory += [r for r in since if (r[name], r[at]) == (o.ns, key)]
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        copied = memory if t == "memory" else rows.result_rows
        _put_back(ch_client, o.org, t, copied, rows.column_names)
    head = await o.call("memory.get", k)
    assert (head["found"], head["status"]) == (True, "active"), head
    derived = "the key: the copy holds it deleted"
    if rewritten:
        derived = "the value it removed: the copy holds a later one"
    issued = f", only the rows derived from {derived}"
    if shadow and not kept:
        issued += f", and {restore_carry._OTHER_NAME}"
    stays = another_source or kept
    skipped = "the copy holds a later version" if rewritten else "deleted in the copy"
    rows_of_it = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content_excerpt, {s:String}) > 0"
    )
    for apply, status in (
        (False, f"would issue{issued}"),
        (True, f"issued{issued}"),
        (True, f"skipped: {skipped}"),
    ):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"/{o.ns} {source_id} " in x]
        assert line.split(": ", 1)[1] == status, out
        head = await o.call("memory.get", k)
        assert head["found"] is (stays or not apply), (head, out)
        if head["found"]:
            assert head["status"] == ("conflicted" if apply else "active"), (head, out)
        live = _count(ch_client, rows_of_it, o.org, k=summary, s=_DELETED)
        assert bool(live) is (not apply or stays), out
    assert await o.served("u", key) is rewritten


@pytest.mark.parametrize("shadow", ["", "kept", "taken"])
async def test_a_flagged_summary_written_since_the_delete_is_named_once_no_source_is_left(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    shadow: str,
) -> None:
    """An earlier delete of the key flagged a summary built from it alone. A lock wrote the
    summary again between the last delete's tombstone and its judgement, when the backup
    copied loom.memory: the copy serves the deleted text above the tombstone, with a flag
    that may be either delete's. The apply leaves it, names it and exits 3. Nothing is
    named where the copy holds an older version of the key live under the namespace's derived
    shadow. Beside one the delete kept, a memory.delete_version of the target's, the flag is
    the delete's own. One the delete took with the target's shows that the backup came before
    its judgement: the apply tombstones that version and judges the summary, which goes."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    key, summary = f"source-{tag}", f"summary-{tag}"
    await o.set("u", key, _DELETED)
    if shadow:
        _also_in_shadow(ch_client, o.org, o.ns, key, step=-1)
    k = {"agent": "a", "user_id": "u", "memory_key": summary}
    tags = ["consolidated", f"src:{key}", f"stale-source:{key}"]
    written = {"value": f"The vault: {_DELETED}.", "tags": tags, "memory_type": "semantic"}
    await o.call("memory.set", {**k, **written})
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    source = {**k, "memory_key": key}
    if shadow == "kept":
        version = (await o.call("memory.get", source))["version"]
        answer = await o.call("memory.delete_version", {**source, "version": str(version)})
    else:
        answer = await o.call("memory.delete", source)
    assert answer["tombstoned"]
    columns = backup["memory"].column_names
    at, version = columns.index("memory_key"), columns.index("version")
    name = columns.index("namespace")
    since = _rows(ch_client, o.org, "memory").result_rows
    gone = max((r for r in since if (r[name], r[at]) == (o.ns, key)), key=lambda r: r[version])
    beside = [r for r in backup["memory"].result_rows if r[at] == key and r[name] != o.ns]
    (held,) = [list(r) for r in backup["memory"].result_rows if r[at] == summary]
    held[version] = gone[version] + 1
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(
            ch_client,
            o.org,
            t,
            [gone, held, *beside] if t == "memory" else rows.result_rows,
            rows.column_names,
        )
    for apply in (False, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        found = (await o.call("memory.get", k))["found"]
        assert found is not (apply and shadow == "taken"), out
        named = [x for x in out.splitlines() if f"summary {o.org}/{o.ns} {summary} " in x]
        if shadow:
            assert (rc, named) == (0, []), out
            continue
        assert rc == restore_carry.UNCARRIED_EXIT, out
        (line,) = named
        assert f": left: written after the store's tombstone of its source {key}," in line


async def test_a_summary_that_quotes_a_refused_value_is_named_and_the_rest_is_carried(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete before the backup refused a value that a summary of three sources quotes, so
    no write may flag the summary when a second source of it is deleted after the backup.
    The apply carries that delete, flags the key's other summary, and names the one it could
    not flag, which still serves the refused text, on every run, with exit 3, until it is
    deleted."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    refused, gone, lives = (f"{n}-{tag}" for n in ("refused", "gone", "lives"))
    quotes, plain = f"quotes-{tag}", f"plain-{tag}"
    await o.set("u", refused, _DELETED)
    gone_id = await o.set("u", gone, "the vault is on the third floor")
    await o.set("u", lives, "the vault is serviced in May")
    k = {"agent": "a", "user_id": "u"}
    for name, text in ((quotes, f"Third floor, in May: {_DELETED}."), (plain, "Third floor.")):
        tags = ["consolidated", *(f"src:{x}" for x in (refused, gone, lives))]
        body = {**k, "memory_key": name, "value": text, "tags": tags, "memory_type": "semantic"}
        await o.call("memory.set", body)
    assert (await o.call("memory.delete", {**k, "memory_key": refused}))["tombstoned"]
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    ended = datetime.now(UTC)
    assert (await o.call("memory.delete", {**k, "memory_key": gone}))["tombstoned"]
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)

    async def applied() -> tuple[int, str, list[str]]:
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        (line,) = [x for x in out.splitlines() if f"/{o.ns} {gone_id} " in x]
        return rc, line.split(": ", 1)[1], [x for x in out.splitlines() if "  summary " in x]

    for status in ("issued", _SKIPPED):
        rc, line, named = await applied()
        assert (rc, line) == (restore_carry.UNCARRIED_EXIT, status), named
        assert len(named) == 1 and f"{o.ns} {quotes} " in named[0] and gone in named[0], named
        assert "quotes a value a delete refused" in named[0]
        heads = [await o.call("memory.get", {**k, "memory_key": x}) for x in (quotes, plain)]
        assert [(h["found"], h["status"]) for h in heads] == [
            (True, "active"),
            (True, "conflicted"),
        ]
    assert (await o.call("memory.delete", {**k, "memory_key": quotes}))["tombstoned"]
    assert await applied() == (0, _SKIPPED, [])


@pytest.mark.parametrize("written", ["before the delete", "since"])
async def test_a_source_of_more_summaries_than_one_form_field_names_is_carried(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    written: str,
) -> None:
    """One source of 1,500 summaries, each of which cites a 96-byte key of its own too: the
    keys they cite outgrow one form field. The apply judges every one written before the
    delete, which leaves none a source, and names every flagged one written since."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    tag, n = uuid.uuid4().hex[:8], 1500
    key, summary = f"source-{tag}", f"summary-{tag}"
    await o.set("u", key, _DELETED)
    k = {"agent": "a", "user_id": "u", "memory_key": summary}
    tags = ["consolidated", f"src:{key}", f"stale-source:{key}"]
    body = {"value": "The vault has a code.", "tags": tags, "memory_type": "semantic"}
    await o.call("memory.set", {**k, **body})
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    assert (await o.call("memory.delete", {**k, "memory_key": key}))["tombstoned"]
    columns = backup["memory"].column_names
    at = {c: columns.index(c) for c in ("memory_id", "memory_key", "version", "tags", "status")}
    since = _rows(ch_client, o.org, "memory").result_rows
    gone = max((r for r in since if r[at["memory_key"]] == key), key=lambda r: r[at["version"]])
    (one,) = [r for r in backup["memory"].result_rows if r[at["memory_key"]] == summary]
    memory = [gone]
    for i in range(n):
        row = list(one)
        row[at["memory_id"]] = uuid.uuid4()
        row[at["memory_key"]] = f"{summary}-{i}"
        row[at["tags"]] = [*tags, f"src:{i:096d}"]
        if written == "since":
            row[at["version"]], row[at["status"]] = gone[at["version"]] + 1, "conflicted"
        memory.append(row)
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        copied = memory if t == "memory" else rows.result_rows
        _put_back(ch_client, o.org, t, copied, rows.column_names)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    live = _count(
        ch_client,
        "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} "
        "AND tombstoned_at IS NULL AND has(tags, {s:String})",
        o.org,
        s=f"src:{key}",
    )
    named = sum("  summary " in x for x in out.splitlines())
    left = restore_carry.UNCARRIED_EXIT
    assert (rc, live, named) == ((left, n, n) if written == "since" else (0, 0, 0)), out[:2000]


@pytest.mark.parametrize("cleared", [False, True])
async def test_two_deletes_of_a_summarys_sources_leave_no_doubt_of_it(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    cleared: bool,
) -> None:
    """The first delete flags a summary for its other source, which then goes too: by a
    delete, whose tombstone the copy holds and whose judgement it missed, or by a clear
    after the backup. The flag is the first delete's own, since the other source lived when
    it was written. So no run names the summary or exits 3: the second delete's entry
    removes it, and a clear leaves it flagged, as both did in the store."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    tag = uuid.uuid4().hex[:8]
    key, other, summary = f"source-{tag}", f"other-{tag}", f"summary-{tag}"
    owner = "v" if cleared else "u"  # a clear takes every row of its user
    await o.set("u", key, _DELETED)
    await o.set(owner, other, "the vault is on the third floor")
    k = {"agent": "a", "user_id": "u", "memory_key": summary}
    tags = ["consolidated", f"src:{key}", f"src:{other}"]
    text = "The vault on the third floor opens with a code."  # a quote refuses the flag
    await o.call("memory.set", {**k, "value": text, "tags": tags, "memory_type": "semantic"})
    await asyncio.sleep(1.1)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    assert (await o.call("memory.delete", {**k, "memory_key": key}))["tombstoned"]
    assert (await o.call("memory.get", k))["status"] == "conflicted"
    columns = backup["memory"].column_names
    at = columns.index("memory_key")
    memory = _rows(ch_client, o.org, "memory").result_rows
    if cleared:
        ended = datetime.now(UTC)
        await asyncio.sleep(1.1)
        clear = {"agent": "a", "user_id": "v", "confirm_subject": "v"}
        assert (await o.call("memory.clear", clear))["rows_affected"]["loom.memory"] == 1
    else:
        assert (await o.call("memory.delete", {**k, "memory_key": other}))["tombstoned"]
        since = _rows(ch_client, o.org, "memory").result_rows
        memory = [r for r in memory if r[at] != other] + [r for r in since if r[at] == other]
        ended = datetime.now(UTC)
    stands = (await o.call("memory.get", k))["found"]
    assert stands is cleared
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        held = memory if t == "memory" else rows.result_rows
        _put_back(ch_client, o.org, t, held, rows.column_names)
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert summary not in out
        head = await o.call("memory.get", k)
        assert head["found"] is (stands or not apply), (head, out)
        if head["found"]:
            assert head["status"] == "conflicted", (head, out)
    assert not await o.served(owner, other)


async def test_a_delete_carried_over_a_head_the_store_redacted_leaves_none_of_its_text(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backup copied loom.memory before loom.memory_versions had the first version's
    row, so the copy holds that version as the key's head without its history row. After
    the backup the store wrote a second version, redacted the first and deleted the key.
    The apply's delete tombstones the copy's head, which copies its text, after writing the
    head's history row: the redaction then scrubs both, and neither table holds the text."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    k = {"agent": "a", "user_id": "u", "memory_key": "k"}
    first = await o.call("memory.set", {**k, "value": f"the first head: {_HEAD_SECRET}"})
    await asyncio.sleep(1.1)  # the first version's second is before the point's
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    ended = datetime.now(UTC)
    await o.set("u", "k", "the second head")
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    assert (await o.call("memory.delete", k))["tombstoned"]
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        held = rows.result_rows
        if t == "memory_versions":  # copied before the first version's row landed
            at = rows.column_names.index("memory_key")
            held = [r for r in held if r[at] != "k"]
        _put_back(ch_client, o.org, t, held, rows.column_names)
    secret = (
        "SELECT count() FROM loom.{table} WHERE org = {{o:String}} "
        "AND position(value, {{s:String}}) > 0"
    )
    assert _count(ch_client, secret.format(table="memory"), o.org, s=_HEAD_SECRET) == 1
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    for table in ("memory", "memory_versions"):
        assert _count(ch_client, secret.format(table=table), o.org, s=_HEAD_SECRET) == 0, out
    assert not await o.served("u", "k")


@pytest.mark.parametrize(
    "history",
    [
        "copied after the write",
        "copied before it",
        "copied after the delete",
        "written again after the delete",
    ],
)
async def test_a_delete_of_a_key_a_split_backup_holds_no_row_of_retires_its_rows(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    history: str,
) -> None:
    """The backup copied loom.memory before the key was written, and its search rows and
    chunks once a long value was, with loom.memory_versions either way: the copy holds no
    row of the key, and rows search serves without one. After the backup the store
    deleted the key. The apply retires them as the delete did, which `memory.search_trace`
    then no longer returns; the dry run counts them and leaves them, and a second apply
    finds none left. A record of the applied copy carries the delete, which the apply
    keeps in the copy's history: an apply of it to another restore of the backup retires
    them again, and a second finds none left. So it does when the backup copied
    loom.memory_versions after the delete, and the audit log before: the store's tombstone
    there names no removal and no call proves it, and the apply keeps its own beside it,
    which the record of the copy proves by its mark. When the store wrote the key again after
    the delete and the backup copied the derived tables after that write, they hold its
    rows live and the deleted value's retired: the apply leaves them, as the delete never
    removed them."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"deleted-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    early = {
        "copied before it": ("memory", "memory_versions"),
        "copied after the delete": ("memory", "audit_log"),
    }.get(history, ("memory",))
    backup = {t: _rows(ch_client, o.org, t) for t in early}  # before the key is written
    after = ("memory_versions",) if history == "copied after the delete" else ()
    # Longer than a search row's excerpt: it is chunked too.
    value = f"the first head: {_HEAD_SECRET}. " + " ".join(f"note {i}" for i in range(400))
    written = await o.call("memory.set", {**k, "value": value})
    again = history == "written again after the delete"
    if again:
        assert (await o.call("memory.delete", k))["tombstoned"]
        await asyncio.sleep(1.1)  # its chunks are created after the delete's second
        rewrite = f"the rewrite: {_REWRITE}. " + " ".join(f"line {i}" for i in range(400))
        await o.call("memory.set", {**k, "value": rewrite})
    late = (*_TABLES, "memory_chunks")
    backup |= {t: _rows(ch_client, o.org, t) for t in late if t not in (*early, *after)}
    if not again:
        assert (await o.call("memory.delete", k))["tombstoned"]
    backup |= {t: _rows(ch_client, o.org, t) for t in after}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    live = {
        "search": "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content_excerpt, {s:String}) > 0",
        "chunks": "SELECT count() FROM loom.memory_chunks FINAL WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content, {s:String}) > 0",
    }

    def held(text: str = _HEAD_SECRET) -> dict[str, int]:
        return {t: _count(ch_client, sql, o.org, k=key, s=text) for t, sql in live.items()}

    async def traced() -> list[str]:
        body = {**k, "query": _HEAD_SECRET, "top_k": 20}
        hits = (await o.call("memory.search_trace", body))["results"]
        return [h["content_excerpt"] for h in hits if _HEAD_SECRET in h["content_excerpt"]]

    copied, kept = held(), held(_REWRITE)
    assert all(copied.values()) is not again and not await o.served("u", key), copied
    assert all(kept.values()) is again, kept
    assert bool(await traced()) is not again
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        assert written["memory_id"] in line, line
        statuses.append(line.split(": ", 1)[1])
        assert held() == ({"search": 0, "chunks": 0} if apply else copied), out
        assert held(_REWRITE) == kept, out
        assert bool(await traced()) is not (apply or again), out
    retired = "only the rows derived from the key: the copy does not hold it"
    skipped = "skipped: the copy does not hold the key"
    expected = [f"would issue, {retired}", f"issued, {retired}", skipped]
    assert statuses == ([skipped] * 3 if again else expected)
    if again:
        return
    second = tmp_path / "second.jsonl"
    assert await restore_carry.export(store, second, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert held() == copied and await traced()
    statuses = []
    for _ in range(2):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                second, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        lines = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        assert all(written["memory_id"] in line for line in lines), lines
        statuses.append(sorted(line.split(": ", 1)[1] for line in lines))
        assert held() == {"search": 0, "chunks": 0}, out
        assert not await traced(), out
    # The store's tombstone the copy's history holds is unproven beside the apply's.
    store_s = [skipped] if history == "copied after the delete" else []
    assert statuses == [sorted([f"issued, {retired}", *store_s]), [skipped, *store_s]]


@pytest.mark.parametrize("op", ["memory.delete", "memory.delete_version"])
@pytest.mark.parametrize(
    "order", ["derived tables first", "memory tables first", "memory tables first, episodic"]
)
async def test_a_delete_a_split_backup_copied_across_leaves_none_of_the_value_live(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    op: str,
) -> None:
    """After the point the store wrote a long value of a key and deleted it, by a
    memory.delete or a memory.delete_version of that value. The backup copied the search
    rows and chunks of the value and then, after the delete, the memory tables, which
    hold its tombstone; or it copied the memory tables while a short value written before
    the point was the head, and then the search rows and chunks of the long one. Either
    way the copy serves the long value's text without its head, and the apply retires
    it, as the delete did: under the store's tombstone the rows derived from the key,
    over the short head its tombstone and the chunks of the value it lacks. The dry run
    counts them and leaves them, and a second apply finds none left. So too when the short
    head is episodic, a type that writes no chunks: a memory.delete retired every chunk of
    its user's key."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"across-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    derived = ("memory_embeddings", "memory_chunks")
    memory_first = order != "derived tables first"
    if memory_first:
        kind = "episodic" if order.endswith("episodic") else "semantic"
        await o.call("memory.set", {**k, "value": "a short head", "memory_type": kind})
        await asyncio.sleep(1.1)  # its second is before the point's
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES} if memory_first else {}
    # Longer than a search row's excerpt: it is chunked too.
    value = f"the long head: {_HEAD_SECRET}. " + " ".join(f"note {i}" for i in range(400))
    written = await o.call("memory.set", {**k, "value": value, "memory_type": "semantic"})
    backup |= {t: _rows(ch_client, o.org, t) for t in derived}
    held_to = {"version": written["version"]} if op == "memory.delete_version" else {}
    assert (await o.call(op, {**k, **held_to}))["tombstoned"]
    if not memory_first:
        backup |= {t: _rows(ch_client, o.org, t) for t in _TABLES if t not in derived}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    live = {
        "search": "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content_excerpt, {s:String}) > 0",
        "chunks": "SELECT count() FROM loom.memory_chunks FINAL WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content, {s:String}) > 0",
    }

    def held() -> dict[str, int]:
        return {t: _count(ch_client, sql, o.org, k=key, s=_HEAD_SECRET) for t, sql in live.items()}

    async def traced() -> list[str]:
        body = {**k, "query": _HEAD_SECRET, "top_k": 20}
        hits = (await o.call("memory.search_trace", body))["results"]
        return [h["content_excerpt"] for h in hits if _HEAD_SECRET in h["content_excerpt"]]

    copied = held()
    assert all(copied.values()), copied
    assert await traced()
    assert await o.served("u", key) is memory_first  # the short head
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        statuses.append(line.split(": ", 1)[1])
        assert held() == ({"search": 0, "chunks": 0} if apply else copied), out
        assert bool(await traced()) is not apply, out
    assert not await o.served("u", key)
    retired = "only the rows derived from the key: the copy holds it deleted"
    issued = ["would issue", "issued"]
    if not memory_first:
        issued = [f"{status}, {retired}" for status in issued]
    assert statuses == [*issued, "skipped: deleted in the copy"]


async def test_a_record_of_an_applied_copy_keeps_an_earlier_delete_s_reach_over_the_chunks(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the point the store wrote a long value of a key, whose history, search rows and
    chunks the backup copied; it then deleted the value by a memory.delete, wrote a short
    one, which the backup's copy of loom.memory holds as the head, and removed that by a
    memory.delete_version. The apply retires the long value's chunks as the memory.delete
    retired them, and so does an apply of a record of the applied copy to another restore
    of the backup: the tombstone the apply wrote stands for the memory.delete_version, and
    names the memory.delete's reach over the key's chunks."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"reach-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    value = f"the long head: {_HEAD_SECRET}. " + " ".join(f"note {i}" for i in range(400))
    await o.call("memory.set", {**k, "value": value, "memory_type": "semantic"})
    # The audit log too: the copy holds no call of the deletes.
    copied = (*_TABLES, "memory_chunks", "audit_log")
    backup = {t: _rows(ch_client, o.org, t) for t in copied if t != "memory"}
    assert (await o.call("memory.delete", k))["tombstoned"]
    await asyncio.sleep(1.1)  # the short value's second is after the delete's
    short = await o.call("memory.set", {**k, "value": "a short value", "memory_type": "semantic"})
    backup["memory"] = _rows(ch_client, o.org, "memory")
    removed = await o.call("memory.delete_version", {**k, "version": short["version"]})
    assert removed["tombstoned"]
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    live = (
        "SELECT count() FROM loom.memory_chunks FINAL WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content, {s:String}) > 0"
    )

    def held() -> int:  # every chunk of the long value holds a note
        return _count(ch_client, live, o.org, k=key, s="note ")

    record = tmp_path / "carry.jsonl"
    for n in range(2):  # the store's record, then one of the applied copy
        assert await restore_carry.export(store, record, orgs={o.org}) == 0
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        assert held() > 1 and await o.served("u", key), n
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert held() == 0, (n, out)
        assert not await o.served("u", key), (n, out)
        record = tmp_path / f"again-{n}.jsonl"


@pytest.mark.parametrize(("another_head", "cleared"), [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("with_null", [False, True])
async def test_a_delete_version_carried_under_a_lower_chunk_cap_retires_every_chunk_it_wrote(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    another_head: bool,
    cleared: bool,
    with_null: bool,
) -> None:
    """The copy holds a long version and its chunks, written under the default chunk cap;
    after the backup the store removed that version by a memory.delete_version. The apply
    runs under a cap of one chunk and retires every chunk the version wrote, not only those
    today's cap would write; with another agent's head of the key holding the same value,
    which search still serves, it puts every one of them back. `with_null`: the value is an
    object with a null member, which the JSON column's rendering of the row drops: the
    passages are those of the stored text, which the write chunked. `cleared`: the store
    then wrote a short value at the key and cleared the agent, under the default cap; a
    clear retires no chunk, so the other agent's stay as the memory.delete_version left
    them."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.app.set_chunks import set_chunk_identities
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.settings import settings

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"capped-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    text = f"the long head: {_HEAD_SECRET}. " + " ".join(f"note {i}" for i in range(400))
    value: Any = {"z": None, "a": text} if with_null else text
    if another_head:
        await o.call("memory.set", {**k, "agent": "b", "value": value, "memory_type": "semantic"})
    written = await o.call("memory.set", {**k, "value": value, "memory_type": "semantic"})
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in (*_TABLES, "memory_chunks")}
    ended = datetime.now(UTC)
    assert (await o.call("memory.delete_version", {**k, "version": written["version"]}))[
        "tombstoned"
    ]
    live = (
        "SELECT count() FROM loom.memory_chunks FINAL WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND tombstoned_at IS NULL"
    )

    def held() -> int:
        return _count(ch_client, live, o.org, k=key)

    if cleared:
        await asyncio.sleep(1.1)  # the clear's second is after the delete's
        await o.set("u", key, "a short value")
        clear = {"agent": "a", "user_id": "u", "confirm_subject": "a"}
        assert (await o.call("memory.clear", clear))["total"] >= 1
        stored = held()
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    copied = held()
    assert copied == len(set_chunk_identities(value, "semantic", key)) > 1
    if cleared:  # the store kept the other agent's
        assert stored >= copied, stored
    else:
        monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 1)
    for apply in (False, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert held() == (copied if another_head or not apply else 0), out
    head = (
        "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} AND agent = 'a' "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, head, o.org, k=key) == 0
    assert await o.served("u", key, agent="b") is another_head


@pytest.mark.parametrize(
    "case",
    [
        "a later head",
        "a later head, after a memory.delete_version",
        "a summary of it",
        "an unproven delete",
        "an unproven delete of a summarized key",
        "an unproven delete of a summarized key, under a later head",
    ],
)
async def test_a_split_backup_s_rows_of_a_deleted_value_go_whatever_holds_its_key(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """After the point the store wrote a long value of a key. The backup copied its search
    rows and chunks, and then, after the store deleted it, the memory tables. When the
    store wrote the key again before that copy, the copy serves the later head: the apply
    keeps it and retires the deleted value's rows, within the delete's own bound. A
    summary built from the key, which the delete tombstoned, keeps a live search row in
    the copy: the apply retires it with the key's. A delete the record does not prove
    leaves the key's rows, names its line and exits 3, and still retires the summary's,
    which the copy holds tombstoned; a write of the key and its delete retire them. The
    dry run counts them and leaves them, and a second apply finds none left. The backup
    copied the audit log with the search rows, before the delete, so no call in it proves
    the store's tombstone: a record of the applied copy carries the delete by the
    tombstone the apply kept in its history, below a later head, and its apply to another
    restore of the backup retires the rows again."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key, summary = f"split-{uuid.uuid4().hex[:8]}", f"summary-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    derived = ("memory_embeddings", "memory_chunks", "audit_log")
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    # Longer than a search row's excerpt: it is chunked too.
    value = f"the long head: {_HEAD_SECRET}. " + " ".join(f"note {i}" for i in range(400))
    written = await o.call("memory.set", {**k, "value": value})
    later = case.startswith("a later head") or case.endswith("under a later head")
    unproven = case.startswith("an unproven")
    summarized = "summar" in case
    if summarized:
        tags = ["consolidated", f"src:{key}"]
        built = {**k, "memory_key": summary, "value": "a summary of the vault", "tags": tags}
        await o.call("memory.set", built)
    backup = {t: _rows(ch_client, o.org, t) for t in derived}
    if case.endswith("memory.delete_version"):
        deleted = await o.call("memory.delete_version", {**k, "version": written["version"]})
    else:
        deleted = await o.call("memory.delete", k)
        assert deleted["dependents_tombstoned"] == summarized
    assert deleted["tombstoned"]
    if later:
        await asyncio.sleep(1.1)  # its second is after the delete's
        await o.call("memory.set", {**k, "value": "a later head"})
    backup |= {t: _rows(ch_client, o.org, t) for t in _TABLES if t not in derived}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    lines = record.read_text().splitlines()
    (n,) = [i for i, x in enumerate(lines, 1) if json.loads(x).get("kind") == "memory_delete"]
    if unproven:  # as when the audit log no longer holds its call
        lines[n - 1] = json.dumps({**json.loads(lines[n - 1]), "unproven": True})
        record.write_text("\n".join(lines) + "\n")

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    live = {
        "search": "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content_excerpt, {s:String}) > 0",
        "chunks": "SELECT count() FROM loom.memory_chunks FINAL WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content, {s:String}) > 0",
    }

    def held() -> dict[str, int]:
        found = {t: _count(ch_client, sql, o.org, k=key, s=_HEAD_SECRET) for t, sql in live.items()}
        return found | {"summary": _count(ch_client, live["search"], o.org, k=summary, s="")}

    async def traced() -> list[str]:
        body = {**k, "query": _HEAD_SECRET, "top_k": 20}
        hits = (await o.call("memory.search_trace", body))["results"]
        return [h["content_excerpt"] for h in hits if _HEAD_SECRET in h["content_excerpt"]]

    copied = held()
    assert copied["search"] and copied["chunks"], copied
    assert copied["summary"] == summarized, copied
    assert await traced()
    assert await o.served("u", key) is later
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == (restore_carry.UNCARRIED_EXIT if unproven else 0), out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        assert written["memory_id"] in line, line
        statuses.append(line.split(": ", 1)[1])
        gone = apply and not unproven
        left = copied | {"summary": 0} if apply else copied
        assert held() == ({"search": 0, "chunks": 0, "summary": 0} if gone else left), out
        assert bool(await traced()) is not gone, out
    if unproven:
        assert all(s.startswith("not carried: ") and f"line {n} " in s for s in statuses)
        if later:  # the copy's later head stays, and the rows beside it
            assert (await o.call("memory.get", k))["value"] == "a later head"
            return
        await o.call("memory.set", {**k, "value": "written to be deleted"})
        assert (await o.call("memory.delete", k))["tombstoned"]
        assert held() == {"search": 0, "chunks": 0, "summary": 0}
        return
    if later:
        assert (await o.call("memory.get", k))["value"] == "a later head"
        rows, skipped = restore_carry._REMOVED_ROWS, "skipped: the copy holds a later version"
    else:
        assert not await o.served("u", key)
        rows, skipped = restore_carry._DELETED_ROWS, "skipped: deleted in the copy"
    assert statuses == [f"would issue, {rows}", f"issued, {rows}", skipped]
    second = tmp_path / "second.jsonl"
    assert await restore_carry.export(store, second, orgs={o.org}) == 0
    for t, rows_of in backup.items():
        _put_back(ch_client, o.org, t, rows_of.result_rows, rows_of.column_names)
    assert held() == copied
    for again in (False, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                second, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        found = [x.split(": ", 1)[1] for x in out.splitlines() if f"memory_delete {o.org}/" in x]
        # The apply's tombstone carries the delete; the store's beside it, if the copy's
        # history holds it, names no removal the audit log proves and is skipped.
        issued = [x for x in found if x.startswith("issued")]
        assert issued == ([] if again else [f"issued, {rows}"]), out
        assert all(x == skipped for x in found if x not in issued), out
        assert held() == {"search": 0, "chunks": 0, "summary": 0}, out
        assert not await traced(), out


@pytest.mark.parametrize("memory_type", ["semantic", "meeting-notes", ""])
async def test_a_delete_carried_over_an_older_head_keeps_a_later_write_s_rows(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    memory_type: str,
) -> None:
    """The backup copied loom.memory while a short value written after the point was the
    key's head. The store then wrote a long value, deleted it and, a second later, wrote
    another, and the backup copied the derived tables, which hold the last one's search
    row and chunks live. The apply tombstones the short head, which the delete removed,
    and leaves the later write's chunks, which it never removed; so it does for a type of
    the operator's own, whose name holds what no identifier does. The later write's search
    row goes: the copy holds no version of that write, and no deletion leaves a live
    vector of a key whose head is deleted."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"older-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    typed = {**k, "memory_type": memory_type}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    await o.call("memory.set", {**typed, "value": "a short head"})
    backup = {"memory": _rows(ch_client, o.org, "memory")}
    value = f"the long head: {_HEAD_SECRET}. " + " ".join(f"note {i}" for i in range(400))
    await o.call("memory.set", {**typed, "value": value})
    assert (await o.call("memory.delete", k))["tombstoned"]
    await asyncio.sleep(1.1)  # its chunks are created after the delete's second
    rewrite = f"the rewrite: {_REWRITE}. " + " ".join(f"line {i}" for i in range(400))
    await o.call("memory.set", {**typed, "value": rewrite})
    backup |= {t: _rows(ch_client, o.org, t) for t in (*_TABLES, "memory_chunks") if t != "memory"}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    live = {
        "search": "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content_excerpt, {s:String}) > 0",
        "chunks": "SELECT count() FROM loom.memory_chunks FINAL WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND position(content, {s:String}) > 0",
    }

    def held(text: str) -> dict[str, int]:
        return {t: _count(ch_client, sql, o.org, k=key, s=text) for t, sql in live.items()}

    kept = held(_REWRITE)
    assert all(kept.values()), kept
    assert held(_HEAD_SECRET) == {"search": 0, "chunks": 0}
    assert await o.served("u", key)  # the short head
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        statuses.append(line.split(": ", 1)[1])
        assert held(_REWRITE) == (kept | {"search": 0} if apply else kept), out
        assert await o.served("u", key) is not apply, out
    assert statuses == ["would issue", "issued", "skipped: deleted in the copy"]
    # A record of the applied copy names the delete at its own time, not the apply's, and
    # an apply of it to the copy leaves the later write's chunks too.
    again = tmp_path / "again.jsonl"
    assert await restore_carry.export(store, again, orgs={o.org}) == 0
    entries = [json.loads(x) for x in again.read_text().splitlines()]
    deletes = [e for e in entries if e.get("kind") == "memory_delete"]
    made = {e["at"] for e in map(json.loads, record.read_text().splitlines()) if "memory_key" in e}
    assert {e["at"] for e in deletes} == made, deletes
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            again, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert held(_REWRITE) == kept | {"search": 0}, out


async def test_a_delete_of_another_type_keeps_a_run_recorded_after_a_procedure_s_delete(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One writer deleted its procedure at a key; a second later another writer stored a
    procedure there and recorded a run, and the first stored a note at the key. The backup
    copied every table, and the store then deleted the note, which removed no procedure:
    the other writer's run stays in the store. The apply, and a second apply, keep it, as
    does an apply of a record of the applied copy to another restore of the backup: a
    procedure's runs go only by the last delete that removed a procedure."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    name = f"ledger-{uuid.uuid4().hex[:8]}"
    added = {"name": name, "situation": "A procedure whose runs are kept", "steps": ["a", "b"]}
    key = str((await o.call("procedure.add", {**added, "agent": "a"}))["memory_key"])
    assert (await o.call("memory.delete", {"agent": "a", "memory_key": key}))["tombstoned"]
    await asyncio.sleep(1.1)  # the other writer's run is recorded after the delete's second
    # Of other steps: the delete refused the first one's value.
    other = {**added, "agent": "b", "steps": ["c", "d"]}
    assert (await o.call("procedure.add", other))["memory_key"] == key

    async def recorded() -> dict[str, Any] | None:
        r = await o.post("procedure.record_run", {"agent": "b", "memory_key": key, "ok": True})
        return r.json() if r.status_code == 200 else None

    await eventually(recorded, description="the other writer's procedure takes a run")
    await o.set("-", key, "a note of the first writer's")
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    tables = (*_TABLES, "procedure_runs")
    backup = {t: _rows(ch_client, o.org, t) for t in tables}
    ended = datetime.now(UTC)
    assert (await o.call("memory.delete", {"agent": "a", "memory_key": key}))["tombstoned"]
    runs = (
        "SELECT count() FROM loom.procedure_runs WHERE org = {o:String} AND memory_key = {k:String}"
    )
    assert _count(ch_client, runs, o.org, k=key) == 1  # the store keeps the other writer's
    # The first writer's row of the key, live, and the other's.
    heads = (
        "SELECT countIf(agent = 'a'), countIf(agent = 'b') FROM loom.memory FINAL "
        "WHERE org = {o:String} AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )

    def live() -> tuple[int, int]:
        rows = ch_client.query(heads, settings=_SEQUENTIAL, parameters={"o": o.org, "k": key})
        return tuple(rows.result_rows[0])

    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    async def applied(path: Path) -> None:
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        assert live() == (1, 1)
        for _ in range(2):
            with pipeline_actor(cli_actor("restore-carry")):
                rc = await restore_carry.apply_record(
                    path, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
                )
            out = capsys.readouterr().out
            assert rc == 0, out
            assert _count(ch_client, runs, o.org, k=key) == 1, out
            assert live() == (0, 1), out

    await applied(record)
    again = tmp_path / "again.jsonl"
    assert await restore_carry.export(store, again, orgs={o.org}) == 0
    await applied(again)


async def test_a_carried_delete_of_a_procedure_retires_its_runs_under_the_delete_s_path(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A procedure with a run, copied whole by the backup, then deleted: the apply
    tombstones the copy's head and deletes its run, as the delete did, under the delete's
    governed path, whose record it writes first (`_journalled`)."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    added = {"name": f"runs-{uuid.uuid4().hex[:8]}", "situation": "A run", "steps": ["a", "b"]}
    key = str((await o.call("procedure.add", {**added, "agent": "a"}))["memory_key"])

    async def recorded() -> dict[str, Any] | None:
        r = await o.post("procedure.record_run", {"agent": "a", "memory_key": key, "ok": True})
        return r.json() if r.status_code == 200 else None

    await eventually(recorded, description="the procedure takes a run")
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in (*_TABLES, "procedure_runs")}
    ended = datetime.now(UTC)
    assert (await o.call("memory.delete", {"agent": "a", "memory_key": key}))["tombstoned"]
    runs = (
        "SELECT count() FROM loom.procedure_runs WHERE org = {o:String} AND memory_key = {k:String}"
    )
    assert _count(ch_client, runs, o.org, k=key) == 0
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, runs, o.org, k=key) == 1
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _count(ch_client, runs, o.org, k=key) == 0, out
    assert not await o.served("-", key)


@pytest.mark.parametrize("removal", ["clear", "sweep"])
async def test_a_carried_clear_or_sweep_keeps_another_writer_s_procedure_run(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    removal: str,
) -> None:
    """Writers a and b store procedures at one key, and b's records a run; the backup
    copies every table, and `memory.clear` of a, or a blacklist sweep of a step only a's
    names, then tombstones a's row and its search rows alone: the store keeps b's run,
    whose ledger is the key's. The apply tombstones a's row and keeps the run, and so does
    an apply of a record of the applied copy to another restore of the backup."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    added = {
        "name": f"kept-{uuid.uuid4().hex[:8]}",
        "situation": "Two writers",
        "steps": ["a", "b"],
    }
    own = f"firstonly{uuid.uuid4().hex[:8]}"  # a step only a's procedure names
    first = {**added, "steps": [own, "b"]} if removal == "sweep" else added
    key = str((await o.call("procedure.add", {**first, "agent": "a"}))["memory_key"])
    assert (await o.call("procedure.add", {**added, "agent": "b"}))["memory_key"] == key

    async def recorded() -> dict[str, Any] | None:
        r = await o.post("procedure.record_run", {"agent": "b", "memory_key": key, "ok": True})
        return r.json() if r.status_code == 200 else None

    await eventually(recorded, description="b's procedure takes a run")
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in (*_TABLES, "procedure_runs")}
    ended = datetime.now(UTC)
    if removal == "sweep":
        swept = await o.call("blacklist.add", {"pattern": own, "reason": "r", "sweep": True})
        assert swept["swept"] == 1, swept
    else:
        clear = {"agent": "a", "user_id": "*", "confirm_subject": "a"}
        assert (await o.call("memory.clear", clear))["rows_affected"]["loom.memory"] == 1
    runs = (
        "SELECT count() FROM loom.procedure_runs WHERE org = {o:String} AND memory_key = {k:String}"
    )
    assert _count(ch_client, runs, o.org, k=key) == 1  # the store keeps b's
    heads = (
        "SELECT countIf(agent = 'a'), countIf(agent = 'b') FROM loom.memory FINAL "
        "WHERE org = {o:String} AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )

    def live() -> tuple[int, int]:
        rows = ch_client.query(heads, settings=_SEQUENTIAL, parameters={"o": o.org, "k": key})
        return tuple(rows.result_rows[0])

    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    async def applied(path: Path) -> None:
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        assert live() == (1, 1)
        for _ in range(2):
            with pipeline_actor(cli_actor("restore-carry")):
                rc = await restore_carry.apply_record(
                    path, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
                )
            out = capsys.readouterr().out
            assert rc == 0, out
            assert live() == (0, 1), out
            assert _count(ch_client, runs, o.org, k=key) == 1, out

    await applied(record)
    again = tmp_path / "again.jsonl"
    assert await restore_carry.export(store, again, orgs={o.org}) == 0
    await applied(again)


async def test_a_carried_sweep_of_a_decision_closes_its_record_and_names_the_kind_again(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blacklist sweep of a decision tombstones its row and closes its record, as the
    store's sweep does: the apply does both in a copy from before the sweep, and a record
    of that applied copy names the kind the sweep retired the records of, apart from a
    delete's types, so its apply to another restore of the backup closes the record too."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.decision_scope import decision_key
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    own = f"sweptdecision{uuid.uuid4().hex[:8]}"
    fields = {
        "category": "storage",
        "scenario": f"which store holds the {own} ledger",
        "reasoning": "a single table fits the read path",
        "outcome": "a single table",
        "alternatives": ["one table per tenant"],
    }
    key = decision_key(fields["category"], fields["scenario"])
    await o.call("decision.record", {"agent": "decider", **fields})
    records = (
        "memory_records",
        "memory_record_versions",
        "memory_record_fields",
        "memory_record_conflicts",
    )
    active = (
        "SELECT count() FROM loom.memory_records FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND status = 'active' AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, active, o.org, k=key) == 1
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in (*_TABLES, *records)}
    ended = datetime.now(UTC)
    swept = await o.call("blacklist.add", {"pattern": own, "reason": "r", "sweep": True})
    assert swept["swept"] == 1, swept
    assert _count(ch_client, active, o.org, k=key) == 0  # the store's sweep closed it
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))

    async def applied(path: Path) -> None:
        assert await restore_carry.export(store, path, orgs={o.org}) == 0
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        assert _count(ch_client, active, o.org, k=key) == 1
        assert await o.served("-", key, agent="decider")
        for _ in range(2):
            with pipeline_actor(cli_actor("restore-carry")):
                rc = await restore_carry.apply_record(
                    path, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
                )
            out = capsys.readouterr().out
            assert rc == 0, out
            assert _count(ch_client, active, o.org, k=key) == 0, out
            assert not await o.served("-", key, agent="decider"), out

    def deletes(path: Path) -> list[dict[str, Any]]:
        entries = [json.loads(x) for x in path.read_text().splitlines()[1:]]
        return [e for e in entries if e["kind"] == "memory_delete" and e["memory_key"] == key]

    await applied(tmp_path / "carry.jsonl")
    (first,) = deletes(tmp_path / "carry.jsonl")
    assert first["swept"] and "removed_types" not in first, first
    await applied(tmp_path / "again.jsonl")
    (again,) = deletes(tmp_path / "again.jsonl")
    assert again["swept"] and again["removed_types"] == [], again
    assert [t for t, _, _ in again["swept_types"]] == ["decision"], again


@pytest.mark.parametrize("case", ["a later decision", "an episodic head before it"])
async def test_a_decision_delete_carried_over_an_older_head_retires_only_its_writer_s_record(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """The backup copied loom.memory while the key's head was older than a delete of a
    decision there, and the record tables after. A decision recorded again at the key a
    second after the delete keeps its record: the apply closes the deleted writer's
    records below the delete's version only. A copy's head of another type, an episodic
    row the decision replaced, still has the deleted decision's record retired: the apply
    retires by the types the delete removed, not the head's. A record of that applied
    copy names those types too, and its apply to another restore of the backup retires
    the record so."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.decision_scope import decision_key
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    fields = {
        "category": "storage",
        "scenario": f"which store holds the ledger {uuid.uuid4().hex[:8]}",
        "reasoning": "a single table fits the read path",
        "outcome": "a single table",
        "alternatives": ["one table per tenant"],
    }
    key = decision_key(fields["category"], fields["scenario"])
    k = {"agent": "decider", "user_id": "-", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    episodic = case.startswith("an episodic head")
    if episodic:  # the memory tables before the decision: no row of it is in the copy
        await o.call("memory.set", {**k, "value": "an episode", "memory_type": "episodic"})
        backup = {t: _rows(ch_client, o.org, t) for t in ("memory", "memory_versions")}
    await o.call("decision.record", {"agent": "decider", **fields})
    if not episodic:
        backup = {"memory": _rows(ch_client, o.org, "memory")}
    records = (
        "memory_records",
        "memory_record_versions",
        "memory_record_fields",
        "memory_record_conflicts",
    )
    if episodic:  # the record tables before the delete, which retired the record
        backup |= {t: _rows(ch_client, o.org, t) for t in records}
    assert (await o.call("memory.delete", k))["tombstoned"]
    if not episodic:
        await asyncio.sleep(1.1)  # the next record is made after the delete's second
        later = {**fields, "outcome": "one table per tenant", "alternatives": ["one table"]}
        await o.call("decision.record", {"agent": "decider", **later})
    copied = (*_TABLES, *records)
    backup |= {t: _rows(ch_client, o.org, t) for t in copied if t not in backup}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    active = (
        "SELECT count() FROM loom.memory_records FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND status = 'active' AND tombstoned_at IS NULL"
    )
    held = _count(ch_client, active, o.org, k=key)
    assert held == 1, held
    assert await o.served("-", key, agent="decider")
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/{o.ns} " in x]
        statuses.append(line.split(": ", 1)[1])
        # The later decision's record stays; the deleted one's goes with its carry.
        kept = 1 if not episodic or not apply else 0
        assert _count(ch_client, active, o.org, k=key) == kept, out
        assert await o.served("-", key, agent="decider") is not apply, out
    assert statuses == ["would issue", "issued", "skipped: deleted in the copy"]
    if not episodic:
        return
    again = tmp_path / "again.jsonl"
    assert await restore_carry.export(store, again, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, active, o.org, k=key) == 1
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            again, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _count(ch_client, active, o.org, k=key) == 0, out


@pytest.mark.parametrize(
    "shape", ["hashed", "placeholder hash", "a copy at the head", "redacted after the apply"]
)
async def test_a_tombstone_carried_over_a_split_backup_s_head_leaves_none_of_its_text(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    """The backup copied loom.memory while the first version was the key's head, and
    loom.memory_versions once a second version, of other text, had landed. After the
    backup the store redacted the first and deleted the key. The apply's delete tombstones
    the copy's head, which copies the first version's text past the second's, where the
    copies a text names stop; its trace names the head, which the redaction scrubs it
    with, and a second apply finds nothing left. So too when the copy holds the first
    under the placeholder hash of a row written before hashes, which names no text to
    follow, and when the copy's head is a touch's copy of the first, which the store's
    redaction scrubbed as a copy. A `memory.redact` of the first on the restored store,
    whose record carried no redaction, scrubs the tombstone too. The second version, which
    the store never redacted, keeps its text in the copy's history, as in the store's."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    k = {"agent": "a", "user_id": "u", "memory_key": "k"}
    first = await o.call("memory.set", {**k, "value": f"the first head: {_HEAD_SECRET}"})
    if shape == "a copy at the head":
        assert (await o.call("memory.touch", {**k, "ttl_seconds": 86_400}))["touched"]
    await asyncio.sleep(1.1)  # the first version's second is before the point's
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    memory = _rows(ch_client, o.org, "memory")  # copied while the first's text was the head
    await o.set("u", "k", "the second head")
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    backup["memory"] = memory
    ended = datetime.now(UTC)
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    after = shape == "redacted after the apply"
    if not after:
        assert (await o.call("memory.redact", scrub))["redacted"]
    assert (await o.call("memory.delete", k))["tombstoned"]
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    unhashed = b"0".ljust(64, b"\0")  # the placeholder, as its FixedString column holds it
    for t, rows in backup.items():
        held = rows.result_rows
        if shape == "placeholder hash" and t in ("memory", "memory_versions"):
            version, sha = (rows.column_names.index(c) for c in ("version", "content_sha256"))
            ours = first["version"]
            held = [[*r[:sha], unhashed, *r[sha + 1 :]] if r[version] == ours else r for r in held]
        _put_back(ch_client, o.org, t, held, rows.column_names)
    secret = (
        "SELECT count() FROM loom.{table} WHERE org = {{o:String}} "
        "AND position(value, {{s:String}}) > 0"
    )
    assert _count(ch_client, secret.format(table="memory"), o.org, s=_HEAD_SECRET) >= 1
    for _ in range(2):  # the second finds nothing left
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        for table in ("memory", "memory_versions"):
            held = _count(ch_client, secret.format(table=table), o.org, s=_HEAD_SECRET)
            assert (held > 0) is after, (table, out)
        second = secret.format(table="memory_versions")
        assert _count(ch_client, second, o.org, s="the second head") >= 1, out
    if after:
        assert (await o.call("memory.redact", scrub))["redacted"]
        for table in ("memory", "memory_versions"):
            assert _count(ch_client, secret.format(table=table), o.org, s=_HEAD_SECRET) == 0
    assert not await o.served("u", "k")


@pytest.mark.parametrize(
    "fresh", ["the fresh promoted text", "the redacted version's text", "[REDACTED]"]
)
@pytest.mark.parametrize("shared", ["copied after the redaction", "copied before the write"])
async def test_a_redaction_of_a_version_a_split_backup_lacks_clears_its_rows(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    shared: str,
    fresh: str,
) -> None:
    """The backup copied the memory tables before the first version was written, and the
    search and cache tables once its search row was written, it was promoted to a shared
    copy with its own search row, and an answer and a precedent quoting it were stored, the
    key in their windows. After the backup the store replaced the version and redacted it,
    which scrubbed all of them. The backup copied the shared copies after that, or before
    the write, when the copy holds no promotion of the key. The copy does not hold the
    version: the apply scrubs the key's search row holding its text, which
    `memory.search_trace` reads directly, and the shared copy's, which the record names
    when the copy holds no row of it, and deletes the cached answer and the precedent of
    its key; the dry run counts them and leaves them, and a second apply finds nothing
    left. A record of the applied copy carries the redaction, which the apply keeps in the
    copy's history with the shared copies the record names: an apply of it to another
    restore of the backup scrubs them all again, and a second finds the version
    redacted. Text promoted at the key a second after the redaction, within the clocks'
    bound, is a successor of the scrubbed copy, which an apply of a later record of the copy
    leaves with its search row, the redacted version's own text too, and the redaction
    marker as a promotion's own text, whose search row holds that text alone. The row each
    apply keeps in the copy's history names the version's writer and class as the store's
    row does."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"quoted-{uuid.uuid4().hex[:8]}"
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    late = ("memory_embeddings", "llm_response_cache", "memory_ask_precedents")
    promotions = ("shared", "shared_versions")
    # The memory tables before the key is written; the rest once it is.
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES if t not in late}
    if shared == "copied before the write":
        backup |= {t: _rows(ch_client, o.org, t) for t in promotions}
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    first = await o.call("memory.set", {**k, "value": f"the first head: {_HEAD_SECRET}"})
    await o.call("memory.promote", k)
    quote = f"the answer quotes {_HEAD_SECRET}"
    ch_client.insert(
        "loom.llm_response_cache",
        [["m", uuid.uuid4().hex, o.org, o.ns, "answer", quote, [key]]],
        column_names=["model", "key", "org", "namespace", "stage", "text", "window_keys"],
    )
    ch_client.insert(
        "loom.memory_ask_precedents",
        [[o.org, o.ns, uuid.uuid4().hex * 2, "which code?", quote, [key], [key]]],
        column_names=[
            "org",
            "namespace",
            "precedent_key",
            "question",
            "answer",
            "cited_keys",
            "window_keys",
        ],
    )
    excerpt = "memory_key = {k:String} AND position(content_excerpt, {s:String}) > 0"
    # What holds the text, by the table it is in: the key's own search row and the shared
    # copy's, apart.
    quoting = {
        "llm_response_cache": ("llm_response_cache", "has(window_keys, {k:String})"),
        "memory_ask_precedents": ("memory_ask_precedents", "has(window_keys, {k:String})"),
        "search row": ("memory_embeddings", f"{excerpt} AND scope != 'shared'"),
        "shared search row": ("memory_embeddings", f"{excerpt} AND scope = 'shared'"),
    }

    def held(name: str) -> int:
        table, where = quoting[name]
        sql = f"SELECT count() FROM loom.{table} WHERE org = {{o:String}} AND {where}"
        return _count(ch_client, sql, o.org, k=key, s=_HEAD_SECRET)

    texts = tuple(quoting)
    assert all(held(t) for t in texts), {t: held(t) for t in texts}
    backup |= {t: _rows(ch_client, o.org, t) for t in late}  # copied after the memory tables
    ended = datetime.now(UTC)
    await o.set("u", key, "the second head")
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    redacted = datetime.now(UTC)
    assert not any(held(t) for t in texts), {t: held(t) for t in texts}  # the store's scrub
    if shared == "copied after the redaction":
        backup |= {t: _rows(ch_client, o.org, t) for t in promotions}
    assert _count(
        ch_client,
        "SELECT count() FROM loom.shared WHERE org = {o:String} AND memory_key = {k:String} "
        "AND value = {r:String}",
        o.org,
        k=key,
        r='"[REDACTED]"',
    )
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    ((actor, source_class),) = wrote = _writers(
        ch_client, o.org, o.ns, key, "redacted_at IS NOT NULL"
    )
    assert actor and source_class

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    copied = {t: held(t) for t in texts}
    assert all(copied.values()), copied

    async def traced(scope: str = "private") -> list[str]:
        # A shared copy is no writer's: the shared scope is read with none named.
        who: dict[str, str] = k if scope == "private" else {}
        body = {**who, "query": _HEAD_SECRET, "top_k": 20, "scope": scope}
        hits = (await o.call("memory.search_trace", body))["results"]
        return [h["content_excerpt"] for h in hits if _HEAD_SECRET in h["content_excerpt"]]

    assert await traced() and await traced("shared")
    cleared = "only the rows its key and text select: the copy does not hold"
    # A dry run counts them and deletes none; the second apply finds nothing left.
    for n, apply in enumerate((False, True, True)):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f" {first['memory_id']} v" in x]
        assert (cleared in line) is (n < 2), line
        assert line.split(": ", 1)[1].startswith("would issue") is (n == 0), line
        assert {t: held(t) for t in texts} == ({t: 0 for t in texts} if apply else copied), out
        assert bool(await traced()) is not apply, out
        assert bool(await traced("shared")) is not apply, out
    assert _writers(ch_client, o.org, o.ns, key, "redacted_at IS NOT NULL") == wrote
    second = tmp_path / "second.jsonl"
    assert await restore_carry.export(store, second, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert {t: held(t) for t in texts} == copied
    statuses = []
    for _ in range(2):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                second, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f" {first['memory_id']} v" in x]
        statuses.append(line.split(": ", 1)[1])
        assert {t: held(t) for t in texts} == {t: 0 for t in texts}, out
        assert not await traced() and not await traced("shared"), out
    assert statuses[0].startswith(f"issued, {cleared}"), statuses
    assert statuses[1] == "skipped: redacted in the copy", statuses
    # Text promoted at the key since is a later version of the shared copy's key: a record
    # of this copy, applied to a backup whose search and shared tables hold both
    # promotions and whose memory tables neither, scrubs the redacted one alone.
    text = f"the first head: {_HEAD_SECRET}" if fresh == "the redacted version's text" else fresh
    await asyncio.sleep(max(0.0, (redacted - datetime.now(UTC)).total_seconds() + 1.1))
    await o.set("u", key, text)
    await o.call("memory.promote", k)
    (successor,) = ch_client.query(
        "SELECT max(version) FROM loom.shared WHERE org = {o:String} AND memory_key = {k:String}",
        settings=_SEQUENTIAL,
        parameters={"o": o.org, "k": key},
    ).result_rows[0]
    # The successor's rows, by the shared version each is of.
    promoted = {
        "shared": "position(value, {t:String}) > 0",
        "shared_versions": "position(value, {t:String}) > 0",
        "memory_embeddings": "scope = 'shared' AND position(content_excerpt, {t:String}) > 0",
    }

    def copies() -> dict[str, int]:
        return {
            table: _count(
                ch_client,
                f"SELECT count() FROM loom.{table} WHERE org = {{o:String}} "
                f"AND memory_key = {{k:String}} AND {where} AND version >= {{v:UInt64}}",
                o.org,
                k=key,
                t=text,
                v=successor,
            )
            for table, where in promoted.items()
        }

    def named(path: Path) -> dict[str, list[list[Any]]]:
        # The successor among the shared copies of the key the record names, by how: one
        # that holds the marker is listed with the scrubbed ones, no version telling them
        # apart, and its search row says what it serves.
        entries = [json.loads(x) for x in path.read_text().splitlines()[1:]]
        (e,) = [e for e in entries if e.get("memory_id") == first["memory_id"] and "shared" in e]
        return {
            how: [c[:2] for c in e[how] if c[1] >= successor] for how in ("shared", "shared_kept")
        }

    assert all(copies().values()), copies()
    third = tmp_path / "third.jsonl"
    assert await restore_carry.export(store, third, orgs={o.org}) == 0
    held_as = ("shared", "shared_kept") if fresh == "[REDACTED]" else ("shared_kept", "shared")
    assert named(third) == {held_as[0]: [[key, successor]], held_as[1]: []}
    window = backup | {t: _rows(ch_client, o.org, t) for t in (*late, *promotions)}
    for t, rows in window.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            third, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert all(copies().values()), (copies(), out)
    if text == fresh:
        assert not await traced("shared"), out
    # A record of the applied copy names the successor as the third did.
    fourth = tmp_path / "fourth.jsonl"
    assert await restore_carry.export(store, fourth, orgs={o.org}) == 0
    assert named(fourth) == named(third)


@pytest.mark.parametrize(
    "case",
    ["replaced", "rewritten", "rewritten, asked within the clocks' bound", "an older head's text"],
)
async def test_a_redaction_of_a_held_version_carries_its_shared_copy_to_another_restore(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """The backup copied the shared tables before the version was written, the memory
    tables after and before its promotion, and the search rows after it, the shared
    copy's among them. The store then replaced the version and redacted it, and may have
    written its value again at the private key, unpromoted. The copy holds the version:
    the apply's redaction call scrubs the shared copy's search row the record names, even
    where the store's head holds the version's text, which keeps the private head, and its
    `memory.redact` row names that copy, so a record of the applied copy carries it, and
    an apply of that record to another restore of the backup scrubs it again. In the last
    case the version is a later write of an older head's text, which the memory tables
    copied: the copy holds that head and not the version, and the shared copy the record
    names goes while the head, of the same text, stays. In every case an agent's request to
    change the memory, quoting its text, which the search rows' copy holds, goes as the
    store's redaction deleted it."""
    from server.cli import restore_carry
    from server.core import instances
    from server.core.datetimes import naive_utc_now
    from server.core.hashing import sha256_text
    from server.knowledge.store import connected_accounts
    from server.memory.domain.protection import RefusedChange
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store import change_requests

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"promoted-{uuid.uuid4().hex[:8]}"
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    held_late = ("memory", "memory_versions", "memory_embeddings")
    backup = {t: _rows(ch_client, o.org, t) for t in (*_TABLES, "shared", "shared_versions")}
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    first = await o.call("memory.set", {**k, "value": f"the first head: {_HEAD_SECRET}"})
    backup |= {t: _rows(ch_client, o.org, t) for t in held_late[:2]}  # before the promotion
    older_text = case == "an older head's text"
    entity = "only-the-redacted-version"
    if older_text:  # the version the store promotes and redacts holds that head's text
        await o.set("u", key, "another text")
        again = {**k, "value": f"the first head: {_HEAD_SECRET}", "entities": [entity]}
        first = await o.call("memory.set", again)

    def request(text: str, asker: str, at: datetime) -> dict[str, Any]:
        asked = RefusedChange(
            o.org, o.ns, first["memory_id"], key, int(first["version"]), "text", text
        )
        return change_requests.ask_row(
            asked,
            fingerprint=sha256_text(f"{key}:{asker}"),
            requester=asker,
            identity={"agent": "a", "user_id": "u", "session_id": "-"},
            reason=f"it should say {text}",
            base_sha256="",
            asked_by="process:bot",
            asked_agent="bot",
            asked_session="",
            now=at.replace(microsecond=0),
            label=LabelSet((), (), "bot", "agent"),
        )

    await change_requests.put([request(_HEAD_SECRET, "asker", naive_utc_now())], ch=store)
    requests = (
        "SELECT count() FROM loom.memory_change_requests WHERE org = {o:String} "
        "AND memory_key = {k:String} AND requester = {r:String}"
    )

    def asked_held(asker: str = "asker") -> int:
        return _count(ch_client, requests, o.org, k=key, r=asker)

    assert asked_held()
    await o.call("memory.promote", k)
    shared_row = (
        "SELECT count() FROM loom.memory_embeddings WHERE org = {o:String} AND scope = 'shared' "
        "AND memory_key = {k:String} AND position(content_excerpt, {s:String}) > 0"
    )

    def shared_held() -> int:
        return _count(ch_client, shared_row, o.org, k=key, s=_HEAD_SECRET)

    assert shared_held()
    entity_row = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND scope = 'private' AND memory_key = {k:String} AND tombstoned_at IS NULL "
        "AND has(entities, {e:String})"
    )
    assert bool(_count(ch_client, entity_row, o.org, k=key, e=entity)) is older_text
    backup |= {
        t: _rows(ch_client, o.org, t) for t in ("memory_embeddings", "memory_change_requests")
    }
    ended = datetime.now(UTC)
    await o.set("u", key, "the second head")
    # An actor holding the separator of the mark's `reason|actor`.
    scrub = {
        "memory_id": first["memory_id"],
        "version": str(first["version"]),
        "reason": "leak",
        "redacted_by": "team|alice",
    }
    assert (await o.call("memory.redact", scrub))["redacted"]
    if case.startswith("rewritten"):  # the store's head holds the version's text again
        await o.call("memory.set", {**k, "value": f"the first head: {_HEAD_SECRET}"})
    assert not shared_held() and not asked_held()  # the store's scrub
    # Asked after the redaction ended and before the first apply: the store keeps it, and
    # a backup that copied the table after the redaction holds it, as this one does too,
    # past the redaction's end and its clocks' bound, cut to a second here, or within the
    # default bound, where the backup ends after that copy: the record names the requests
    # the store holds. A record of the applied copy bounds the requests by the store's
    # redaction, which its `memory.redact` row names, not by the apply's time.
    within = case == "rewritten, asked within the clocks' bound"
    if not within:
        monkeypatch.setattr(restore_carry, "_asked_margin", lambda: timedelta(seconds=1))
    await asyncio.sleep(2.1)
    later = request("a fresh text", "later", naive_utc_now())
    await change_requests.put([later], ch=store)
    asked_late = _rows(ch_client, o.org, "memory_change_requests")
    asked_early = backup["memory_change_requests"]
    backup["memory_change_requests"] = SimpleNamespace(
        result_rows=[*asked_early.result_rows, *asked_late.result_rows],
        column_names=asked_late.column_names,
    )
    if within:
        ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))

    async def traced() -> list[str]:
        body = {"query": _HEAD_SECRET, "top_k": 20, "scope": "shared"}
        hits = (await o.call("memory.search_trace", body))["results"]
        return [h["content_excerpt"] for h in hits if _HEAD_SECRET in h["content_excerpt"]]

    assert not await traced()

    attributed = (
        "SELECT v.redaction_reason, JSONExtractString(a.subject, 'redacted_by') "
        "FROM loom.memory_versions AS v, loom.audit_log AS a "
        "WHERE v.org = {o:String} AND v.memory_id = toUUID({m:String}) "
        "AND v.redacted_at IS NOT NULL AND a.org = {o:String} "
        "AND a.event_type = 'memory.redact' "
        "AND JSONExtractString(a.subject, 'memory_id') = {m:String}"
    )
    who = {"o": o.org, "m": first["memory_id"]}
    assert ch_client.query(attributed, settings=_SEQUENTIAL, parameters=who).result_rows
    record = tmp_path / "carry.jsonl"
    for n in range(2):  # the store's record, then one of the applied copy
        assert await restore_carry.export(store, record, orgs={o.org}) == 0
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        assert shared_held() and await traced() and asked_held(), n
        assert bool(_count(ch_client, entity_row, o.org, k=key, e=entity)) is older_text, n
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert not shared_held() and not asked_held() and asked_held("later"), (n, out)
        assert not await traced(), (n, out)
        # The redaction's actor as the store's row names it, in the copy's mark and the
        # apply's row.
        assert set(
            ch_client.query(attributed, settings=_SEQUENTIAL, parameters=who).result_rows
        ) <= {("leak|team|alice", "team|alice")}, (n, out)
        if older_text:  # the copy's head, which the store never redacted, keeps its text
            got = await o.call("memory.get", k)
            assert _HEAD_SECRET in json.dumps(got["value"]), (n, out)
            # And no search row of the version, of the same text, holds what the head does
            # not: the store's redaction removed it.
            assert not _count(ch_client, entity_row, o.org, k=key, e=entity), (n, out)
        record = tmp_path / f"again-{n}.jsonl"


@pytest.mark.parametrize("since", ["past the clocks' bound", "within the clocks' bound"])
async def test_a_redaction_s_text_promoted_after_it_stays_shared(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    since: str,
) -> None:
    """The store redacted a version of a key it had never promoted, so the record names no
    copy it scrubbed, then wrote the same text again and promoted it, past the clocks'
    bound or within it. The backup copied the memory tables before the key was written and
    the shared tables after the promotion: the apply leaves the promotion, which the record
    names as one the store holds unscrubbed, as the store did."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"again-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    text = f"the first head: {_HEAD_SECRET}"
    first = await o.call("memory.set", {**k, "value": text})
    await o.set("u", key, "the second head")
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    # Past the redaction's second and the clocks' bound, or within them.
    await asyncio.sleep(_SKEW_S + 1.1 if since.startswith("past") else 1.1)
    await o.set("u", key, text)
    await o.call("memory.promote", k)
    live = (
        "SELECT count() FROM loom.shared FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND position(value, {s:String}) > 0"
    )
    assert _count(ch_client, live, o.org, k=key, s=_HEAD_SECRET) == 1
    backup |= {t: _rows(ch_client, o.org, t) for t in ("shared", "shared_versions")}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, live, o.org, k=key, s=_HEAD_SECRET) == 1
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _count(ch_client, live, o.org, k=key, s=_HEAD_SECRET) == 1, out


async def test_a_promotion_of_the_redaction_marker_stays_shared_in_a_record_of_the_copy(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backup copied the memory tables while the key's head was the promoted version,
    and the shared and search tables after the store redacted that version, which scrubbed
    its shared copy, and, a second later, within the clocks' bound, wrote the redaction
    marker at the key as its own text and promoted it. The record names both copies as
    holding the marker, which no version or time tells apart, and the apply leaves the
    promotion's search row, which holds the marker alone. A record of the applied copy
    names them as the first did, and an apply of it to another restore of the backup leaves
    that row too."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"marker-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    first = await o.call("memory.set", {**k, "value": f"the first head: {_HEAD_SECRET}"})
    await o.call("memory.promote", k)
    backup = {t: _rows(ch_client, o.org, t) for t in ("memory", "memory_versions")}
    await o.set("u", key, "the second head")
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    await asyncio.sleep(1.1)  # past the redaction's second, within the clocks' bound
    marker = "[REDACTED]"
    await o.set("u", key, marker)
    await o.call("memory.promote", k)
    (successor,) = ch_client.query(
        "SELECT max(version) FROM loom.shared WHERE org = {o:String} AND memory_key = {k:String}",
        settings=_SEQUENTIAL,
        parameters={"o": o.org, "k": key},
    ).result_rows[0]
    held = (
        "SELECT count() FROM loom.memory_embeddings WHERE org = {o:String} AND scope = 'shared' "
        "AND memory_key = {k:String} AND version >= {v:UInt64} "
        "AND position(content_excerpt, {t:String}) > 0"
    )
    assert _count(ch_client, held, o.org, k=key, v=successor, t=marker) == 1
    backup |= {
        t: _rows(ch_client, o.org, t) for t in ("shared", "shared_versions", "memory_embeddings")
    }
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))

    def named(path: Path) -> dict[str, list[int]]:
        # The versions of the key's shared copies the record names, by how.
        entries = [json.loads(x) for x in path.read_text().splitlines()[1:]]
        (e,) = [e for e in entries if e.get("memory_id") == first["memory_id"] and "shared" in e]
        return {how: [c[1] for c in e[how] if c[0] == key] for how in ("shared", "shared_kept")}

    async def applied(path: Path) -> None:
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                path, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert _count(ch_client, held, o.org, k=key, v=successor, t=marker) == 1, out

    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    (_, promoted) = named(record)["shared"]
    assert promoted == successor and named(record)["shared_kept"] == []
    await applied(record)
    again = tmp_path / "again.jsonl"
    assert await restore_carry.export(store, again, orgs={o.org}) == 0
    assert named(again) == named(record)
    await applied(again)


def _marker_copies(ch_client: Any, org: str, key: str, version: int) -> int:
    """The shared search rows of the redaction marker at `key` from shared `version` on."""
    return _count(
        ch_client,
        "SELECT count() FROM loom.memory_embeddings WHERE org = {o:String} AND scope = 'shared' "
        "AND memory_key = {k:String} AND version >= {v:UInt64} "
        "AND position(content_excerpt, '[REDACTED]') > 0",
        org,
        k=key,
        v=version,
    )


def _shared_named(path: Path, memory_id: str, key: str) -> dict[str, list[int]]:
    """The versions of `key`'s shared copies the record's first entry of the memory names,
    by how."""
    entries = [json.loads(x) for x in path.read_text().splitlines()[1:]]
    (e,) = [e for e in entries if e.get("memory_id") == memory_id and "shared" in e]
    return {how: [c[1] for c in e[how] if c[0] == key] for how in ("shared", "shared_kept")}


def _newest_shared(ch_client: Any, org: str, key: str) -> int:
    (version,) = ch_client.query(
        "SELECT max(version) FROM loom.shared WHERE org = {o:String} AND memory_key = {k:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org, "k": key},
    ).result_rows[0]
    return int(version)


async def test_a_kept_head_s_record_of_the_copy_keeps_the_marker_s_promotion(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store redacted the promoted version under another head, which scrubbed its
    shared copy, then, a second later, within the clocks' bound, promoted the redaction
    marker as the key's own text and wrote the version's text again. The backup copied the
    memory tables while the version was the head, and the shared and search tables at the
    end. The apply keeps that head, whose text the store's head serves (`_scrub_beside`),
    and scrubs the copies its record names, the marker's promotion among them, whose search
    row holds the marker alone and stays, as it does under a record of the copy."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"kept-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    text = f"the first head: {_HEAD_SECRET}"
    first = await o.call("memory.set", {**k, "value": text})
    await o.call("memory.promote", k)
    backup = {t: _rows(ch_client, o.org, t) for t in ("memory", "memory_versions")}
    await o.set("u", key, "the second head")
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    await asyncio.sleep(1.1)  # past the redaction's second, within the clocks' bound
    await o.set("u", key, "[REDACTED]")
    await o.call("memory.promote", k)
    successor = _newest_shared(ch_client, o.org, key)
    await o.set("u", key, text)  # the store's head serves the version's text again
    assert _marker_copies(ch_client, o.org, key, successor) == 1
    backup |= {
        t: _rows(ch_client, o.org, t) for t in ("shared", "shared_versions", "memory_embeddings")
    }
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))

    async def applied(path: Path, first_run: bool) -> None:
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                path, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        if first_run:  # the copy's head is kept (`_scrub_beside`)
            (line,) = [x for x in out.splitlines() if f" {first['memory_id']} v" in x]
            assert line.endswith(f"issued, {restore_carry._VALUE_KEPT}"), line
        assert _marker_copies(ch_client, o.org, key, successor) == 1, out

    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    names = _shared_named(record, first["memory_id"], key)
    assert names["shared"][-1] == successor and names["shared_kept"] == []
    await applied(record, True)
    again = tmp_path / "again.jsonl"
    assert await restore_carry.export(store, again, orgs={o.org}) == 0
    assert _shared_named(again, first["memory_id"], key) == _shared_named(
        record, first["memory_id"], key
    )
    await applied(again, False)


@pytest.mark.parametrize("late", [False, True], ids=["taken together", "history taken later"])
async def test_a_redacted_promotion_after_the_backup_leaves_the_search_row_of_the_one_before(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    late: bool,
) -> None:
    """The backup holds the key promoted, with its search row. After it the store promoted
    another text over it and redacted that one, which purged every search row of the key: the
    later promotion had replaced the first. The restored copy's `loom.shared` holds no row
    of the later one and serves the first, so the apply leaves its search row, and a second
    apply too. The same where the backup copied the history of shared copies after the later
    promotion (`late`), whose row there loses the text. (A backup that copied the search rows
    after it too is `test_redact_shared_copies`' case: a merge may drop the first's here.)"""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"before-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    text = "the text promoted before the backup"
    await o.set("u", key, text)
    await o.call("memory.promote", k)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    tables = (*_TABLES, "shared", "shared_versions")
    backup = {t: _rows(ch_client, o.org, t) for t in tables}
    ended = datetime.now(UTC)
    leaked = await o.call("memory.set", {**k, "value": f"the leaked text: {_HEAD_SECRET}"})
    await o.call("memory.promote", k)
    if late:
        backup["shared_versions"] = _rows(ch_client, o.org, "shared_versions")
    await o.set("u", key, "the head after it")
    scrub = {"memory_id": leaked["memory_id"], "version": str(leaked["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    held = (
        "SELECT count() FROM loom.memory_embeddings WHERE org = {o:String} AND scope = 'shared' "
        "AND memory_key = {k:String} AND position(content_excerpt, {t:String}) > 0"
    )
    history = (
        "SELECT count() FROM loom.shared_versions WHERE org = {o:String} "
        "AND memory_key = {k:String} AND position(value, {t:String}) > 0"
    )
    assert _count(ch_client, held, o.org, k=key, t=text) == 1
    assert _count(ch_client, history, o.org, k=key, t=_HEAD_SECRET) == late
    for _ in range(2):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert _count(ch_client, held, o.org, k=key, t=text) == 1, out
        assert _count(ch_client, history, o.org, k=key, t=_HEAD_SECRET) == 0, out


async def test_a_second_redaction_under_a_head_of_its_text_bounds_the_copy_the_first_scrubbed(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store promoted the version, redacted it under another head, which scrubbed its
    shared copy, wrote the version's text again as the head and redacted the version again,
    which re-stamps its mark and scrubs no shared copy under that head. The record names the
    copy the first call scrubbed, and an apply to a backup that copied the memory tables
    before the key was written and the shared and search tables before the first redaction
    scrubs the copy's text and its search row."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"again-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in ("memory", "memory_versions")}
    text = f"the first head: {_HEAD_SECRET}"
    first = await o.call("memory.set", {**k, "value": text})
    await o.call("memory.promote", k)
    copy = _newest_shared(ch_client, o.org, key)
    backup |= {
        t: _rows(ch_client, o.org, t) for t in ("shared", "shared_versions", "memory_embeddings")
    }
    await o.set("u", key, "the second head")
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    await o.set("u", key, text)
    await asyncio.sleep(1.1)  # the second call's mark is a later second's
    assert (await o.call("memory.redact", scrub))["redacted"]
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    assert _shared_named(record, first["memory_id"], key) == {"shared": [copy], "shared_kept": []}
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    texts = (
        "SELECT count() FROM loom.{t} WHERE org = {{o:String}} AND memory_key = {{k:String}} "
        "AND position({c}, {{s:String}}) > 0"
    )
    held = {
        "shared": texts.format(t="shared", c="value"),
        "shared search row": texts.format(t="memory_embeddings", c="content_excerpt")
        + " AND scope = 'shared'",
    }
    assert all(_count(ch_client, q, o.org, k=key, s=_HEAD_SECRET) for q in held.values())
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    left = {n: _count(ch_client, q, o.org, k=key, s=_HEAD_SECRET) for n, q in held.items()}
    assert left == {n: 0 for n in held}, out


@pytest.mark.parametrize("how", ["extracted entities", "a later version's tag"])
async def test_a_copy_head_s_search_row_of_its_text_stays_with_the_head_s_terms(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """The backup copied the memory tables while the head held a text, and the search rows
    once the store wrote that text's row again with what the copy's head lacks: the
    entities the extractor found, or a later version of the same text with a tag. After the
    backup the store wrote and redacted another version. The apply keeps the head's search
    row, searchable, with the head's entities: a redaction removes text, and a tag is the
    caller's label."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store.entities import apply_entities_batch

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"terms-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    head_text = "the head text of the key"
    written = await o.call("memory.set", {**k, "value": head_text, "memory_type": "semantic"})
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES if t != "memory_embeddings"}
    if how == "extracted entities":
        found = {"version": int(written["version"]), "entities": ["extracted"]}
        found |= {"org": o.org, "namespace": o.ns, "session_id": "-", **k}
        found["content_sha256"] = written["content_sha256"]
        assert (await apply_entities_batch([found], ch=store))["memory_embeddings"] >= 1
    else:
        await o.set("u", key, "another text")
        await o.call("memory.set", {**k, "value": head_text, "tags": ["later-tag"]})
    row = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND scope = 'private' AND tombstoned_at IS NULL "
        "AND position(content_excerpt, {s:String}) > 0"
    )
    assert _count(ch_client, row, o.org, k=key, s=head_text) == 1
    backup["memory_embeddings"] = _rows(ch_client, o.org, "memory_embeddings")
    ended = datetime.now(UTC)
    secret = await o.call("memory.set", {**k, "value": f"the secret: {_HEAD_SECRET}"})
    await o.set("u", key, "the last head")
    scrub = {"memory_id": secret["memory_id"], "version": str(secret["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert head_text in json.dumps((await o.call("memory.get", k))["value"])

    async def traced() -> list[str]:
        body = {**k, "query": head_text, "top_k": 20, "scope": "private"}
        hits = (await o.call("memory.search_trace", body))["results"]
        return [h["content_excerpt"] for h in hits if head_text in h["content_excerpt"]]

    assert await traced()
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _count(ch_client, row, o.org, k=key, s=head_text) == 1, out
    assert await traced(), out
    extracted = row + " AND has(entities, 'extracted')"
    assert not _count(ch_client, extracted, o.org, k=key, s=head_text), out


@pytest.mark.parametrize(
    ("status", "stored"),
    [
        ("active", "its hash"),
        ("conflicted", "its hash"),
        ("active", "no hash"),
        ("conflicted", "no hash"),
        ("active", "another excerpt"),
    ],
)
async def test_a_held_version_s_search_row_of_the_head_s_text_keeps_none_of_its_entities(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    stored: str,
) -> None:
    """The store wrote a version with an entity, another text, then the first text again
    without it, and redacted the first. The backup copied the search rows after the first
    write and the memory tables after the third: the copy holds the redacted version below
    a head of the same text, and the version's search row with its entity, that version's
    status mirrored on it or another, and its content hash or none, as a build before
    hashes wrote it. The apply's redaction call leaves that row to the head, with the
    head's entities, status and hash: a search row whose status is not its head's, or
    whose hash is not that of its head's value, is refused. A row without a hash is the
    head's by its excerpt, the one the head's value builds. One whose excerpt another
    build cut is proved of no text: the entry fails and the row stays, until
    `memory.reindex` rebuilds the key's rows from its head and an apply again ends it."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"held-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    text = f"the first head: {_HEAD_SECRET}"
    entity = "only-the-redacted-version"
    first = await o.call("memory.set", {**k, "value": text, "entities": [entity]})
    searched = _rows(ch_client, o.org, "memory_embeddings")
    saved = {"status": status} | ({} if stored == "its hash" else {"content_sha256": ""})
    if stored == "another excerpt":
        saved["content_excerpt"] = text
    columns = list(searched.column_names)
    vectors = [
        tuple(saved.get(c, v) for c, v in zip(columns, r, strict=True))
        for r in searched.result_rows
    ]
    await o.set("u", key, "another text")
    await o.call("memory.set", {**k, "value": text})
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES if t != "memory_embeddings"}
    ended = datetime.now(UTC)
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    rows = (
        "SELECT countIf(has(entities, {e:String})), countIf(status = 'active'), "
        "countIf(content_sha256 = {h:String}), count() "
        "FROM loom.memory_embeddings FINAL WHERE org = {o:String} AND scope = 'private' "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )
    sha = str(first["content_sha256"])

    def held() -> tuple[int, int, int, int]:
        params = {"o": o.org, "k": key, "e": entity, "h": sha}
        got = ch_client.query(rows, settings=_SEQUENTIAL, parameters=params)
        return tuple(int(v) for v in got.result_rows[0])  # type: ignore[return-value]

    assert held() == (0, 1, 1, 1)  # the store's
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    _put_back(ch_client, o.org, "memory_embeddings", vectors, searched.column_names)
    for t, rows_of in backup.items():
        _put_back(ch_client, o.org, t, rows_of.result_rows, rows_of.column_names)
    assert held() == (1, int(status == "active"), int(stored == "its hash"), 1)

    async def applied() -> tuple[int, str]:
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
            )
        return rc, capsys.readouterr().out

    rc, out = await applied()
    if stored == "another excerpt":
        assert rc == 1 and "failed: SearchRowUnproven" in out, out
        assert held() == (1, int(status == "active"), 0, 1), out
        body: dict[str, Any] = {"force": True}
        while cursor := (await o.call("memory.reindex", body)).get("next_cursor"):
            body["cursor"] = cursor
        rc, out = await applied()
    assert rc == 0, out
    assert held() == (0, 1, 1, 1), out


async def test_a_request_on_a_profile_built_from_a_redacted_memory_asked_since_stays(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store redacted a fact a profile was built from, which deleted the change
    requests on both keys; two seconds later agents asked to change each memory again,
    within the clocks' bound, which the store keeps. The backup copied the memory tables
    before the redaction and the change requests after those asks: the apply leaves both
    later requests."""
    from server.cli import restore_carry
    from server.core import instances
    from server.core.datetimes import naive_utc_now
    from server.core.hashing import sha256_text
    from server.knowledge.store import connected_accounts
    from server.memory.domain.protection import RefusedChange
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store import change_requests

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    fact_key, card_key = f"fact-{uuid.uuid4().hex[:8]}", f"card-{uuid.uuid4().hex[:8]}"
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    fk = {"agent": "a", "user_id": "u", "memory_key": fact_key}
    fact = await o.call("memory.set", {**fk, "value": f"the fact: {_HEAD_SECRET}"})
    card = {"agent": "-", "user_id": "u", "memory_key": card_key, "memory_type": "profile"}
    card |= {"value": f"the card says {_HEAD_SECRET}"}
    card = await o.call(
        "memory.set", card | {"source_trace": f"profile.fold:card:{fact['memory_id']}"}
    )
    await o.set("u", fact_key, "the second fact")
    backup |= {t: _rows(ch_client, o.org, t) for t in ("memory", "memory_versions")}
    scrub = {"memory_id": fact["memory_id"], "version": str(fact["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    await asyncio.sleep(2.1)

    def request(row: dict[str, Any], key: str, agent: str, asker: str) -> dict[str, Any]:
        asked = RefusedChange(o.org, o.ns, row["memory_id"], key, int(row["version"]), "text", "x")
        return change_requests.ask_row(
            asked,
            fingerprint=sha256_text(f"{key}:{asker}"),
            requester=asker,
            identity={"agent": agent, "user_id": "u", "session_id": "-"},
            reason="it should say x",
            base_sha256="",
            asked_by="process:bot",
            asked_agent="bot",
            asked_session="",
            now=naive_utc_now().replace(microsecond=0),
            label=LabelSet((), (), "bot", "agent"),
        )

    later = [request(fact, fact_key, "a", "on-fact"), request(card, card_key, "-", "on-card")]
    await change_requests.put(later, ch=store)
    asked = (
        "SELECT count() FROM loom.memory_change_requests WHERE org = {o:String} "
        "AND requester = {r:String}"
    )

    def held() -> dict[str, int]:
        return {r: _count(ch_client, asked, o.org, r=r) for r in ("on-fact", "on-card")}

    assert held() == {"on-fact": 1, "on-card": 1}
    backup["memory_change_requests"] = _rows(ch_client, o.org, "memory_change_requests")
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert held() == {"on-fact": 1, "on-card": 1}, out


def _quiet_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """No restore worker ran and no process is live: the apply's checks pass."""
    from server.core import instances
    from server.knowledge.store import connected_accounts

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)


async def test_a_request_asked_since_and_asked_again_stays(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two seconds after the store's redaction an agent asked to change the memory, which
    the backup copied, and then asked the same change again, whose row replaced the first
    once the parts merged: the apply leaves the backup's row of it, as the store holds the
    request."""
    from server.cli import restore_carry
    from server.core.datetimes import naive_utc_now
    from server.core.hashing import sha256_text
    from server.memory.domain.protection import RefusedChange
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store import change_requests

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    key = f"reask-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    fact = await o.call("memory.set", {**k, "value": f"the fact: {_HEAD_SECRET}"})
    await o.set("u", key, "the second fact")
    scrub = {"memory_id": fact["memory_id"], "version": str(fact["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    await asyncio.sleep(2.1)

    def request() -> dict[str, Any]:
        asked = RefusedChange(
            o.org, o.ns, fact["memory_id"], key, int(fact["version"]), "text", "x"
        )
        return change_requests.ask_row(
            asked,
            fingerprint=sha256_text(f"{key}:later"),
            requester="later",
            identity={"agent": "a", "user_id": "u", "session_id": "-"},
            reason="it should say x",
            base_sha256="",
            asked_by="process:bot",
            asked_agent="bot",
            asked_session="",
            now=naive_utc_now().replace(microsecond=0),
            label=LabelSet((), (), "bot", "agent"),
        )

    await change_requests.put([request()], ch=store)
    backup["memory_change_requests"] = _rows(ch_client, o.org, "memory_change_requests")
    ended = datetime.now(UTC)
    await asyncio.sleep(1.1)
    await change_requests.put([request()], ch=store)  # the same change asked again
    ch_client.command("OPTIMIZE TABLE loom.memory_change_requests FINAL")  # as a merge does
    asked = (
        "SELECT count() FROM loom.memory_change_requests WHERE org = {o:String} "
        "AND requester = 'later'"
    )
    assert _count(ch_client, asked, o.org) == 1  # the store's newer row alone
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, asked, o.org) == 1  # the backup's first row
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _count(ch_client, asked, o.org) == 1, out


async def test_a_request_asked_before_the_redaction_and_again_after_it_goes(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent asked to change the memory, quoting its text, just before the store's
    redaction, which deleted the ask, and asked the same change again after it in other
    words, which the store holds. The backup copied the first ask: the apply deletes it, as
    the store holds no row of its text."""
    from server.cli import restore_carry
    from server.core.datetimes import naive_utc_now
    from server.core.hashing import sha256_text
    from server.memory.domain.protection import RefusedChange
    from server.memory.domain.provenance import cli_actor, pipeline_actor
    from server.memory.store import change_requests

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    key = f"reask-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    fact = await o.call("memory.set", {**k, "value": f"the fact: {_HEAD_SECRET}"})
    await o.set("u", key, "the second fact")

    def request(reason: str) -> dict[str, Any]:
        asked = RefusedChange(
            o.org, o.ns, fact["memory_id"], key, int(fact["version"]), "text", "x"
        )
        return change_requests.ask_row(
            asked,
            fingerprint=sha256_text(f"{key}:later"),
            requester="later",
            identity={"agent": "a", "user_id": "u", "session_id": "-"},
            reason=reason,
            base_sha256="",
            asked_by="process:bot",
            asked_agent="bot",
            asked_session="",
            now=naive_utc_now(),
            label=LabelSet((), (), "bot", "agent"),
        )

    await change_requests.put([request(f"it says {_HEAD_SECRET}")], ch=store)
    backup["memory_change_requests"] = _rows(ch_client, o.org, "memory_change_requests")
    scrub = {"memory_id": fact["memory_id"], "version": str(fact["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    quoted = (
        "SELECT count() FROM loom.memory_change_requests WHERE org = {o:String} "
        "AND position(reason, {s:String}) > 0"
    )
    assert _count(ch_client, quoted, o.org, s=_HEAD_SECRET) == 0  # the store's redaction
    await asyncio.sleep(1.1)
    await change_requests.put([request("it should say x")], ch=store)  # asked again
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, quoted, o.org, s=_HEAD_SECRET) == 1  # the backup's first ask
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _count(ch_client, quoted, o.org, s=_HEAD_SECRET) == 0, out


async def test_a_held_version_s_set_aside_note_leaves_the_head_s_search_row(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store set a hypothesis aside with a note, restored it, the same text with no
    note, and redacted the set-aside version, which drops its note. The backup copied the
    search rows while the note was on and the memory tables after the restore: the apply
    leaves the head's search row, without the note."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    who = {"agent": "a", "user_id": "u"}
    claim = "The north gate opens at nine for deliveries."
    key = (await o.call("hypothesis.record", {**who, "name": "north gate", "claim": claim}))[
        "memory_key"
    ]
    note = _DELETED
    await o.call("memory.set_aside", {**who, "memory_key": key, "reason": "other", "note": note})
    rows = (
        "SELECT countIf(arrayExists(t -> position(t, {n:String}) > 0, tags)), count() "
        "FROM loom.memory_embeddings FINAL WHERE org = {o:String} AND memory_key = {k:String} "
        "AND scope = 'private' AND tombstoned_at IS NULL"
    )

    def held() -> tuple[int, int]:
        got = ch_client.query(
            rows, settings=_SEQUENTIAL, parameters={"o": o.org, "k": key, "n": note}
        )
        return tuple(int(v) for v in got.result_rows[0])  # type: ignore[return-value]

    assert held() == (1, 1)
    backup = {"memory_embeddings": _rows(ch_client, o.org, "memory_embeddings")}
    await o.call("memory.set_aside", {**who, "memory_key": key, "restore": True})
    backup |= {t: _rows(ch_client, o.org, t) for t in _TABLES if t != "memory_embeddings"}
    ended = datetime.now(UTC)
    ((mid, version),) = ch_client.query(
        "SELECT toString(memory_id), version FROM loom.memory_versions WHERE org = {o:String} "
        "AND memory_key = {k:String} AND arrayExists(t -> position(t, {n:String}) > 0, tags)",
        settings=_SEQUENTIAL,
        parameters={"o": o.org, "k": key, "n": note},
    ).result_rows
    scrub = {"memory_id": mid, "version": str(version), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["redacted"]
    assert held()[0] == 0  # the store's
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows_of in backup.items():
        _put_back(ch_client, o.org, t, rows_of.result_rows, rows_of.column_names)
    assert held() == (1, 1)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert held() == (0, 1), out


@pytest.mark.parametrize("n", [1000, 8000])
async def test_a_purge_leaves_kept_rows_past_one_form_field(store: Any, n: int) -> None:
    """A purge whose kept rows outgrow a form field, and the URL: the read and the delete
    both run."""
    from server.memory.store import change_requests

    rows = [(str(uuid.uuid4()), f"{i:064x}", f"agent-{i}", f"{i:064x}") for i in range(n)]
    keys = [("a", "u", "-", "k")]
    kept = change_requests.KeptAsks({keys[0]: rows}, datetime(2029, 1, 1))
    bound = {"through": datetime(2030, 1, 1), "kept": kept, "ch": store}
    org = unique_org("kept")
    assert not await change_requests.held_on_keys(org, "n", keys, **bound)
    await change_requests.purge_keys(org, "n", keys, **bound)
    # A store call outside an op's governed path, which the guard counts: none is asked here.
    from server.core import governance_journal

    governance_journal._BYPASS.clear()


async def test_a_profile_version_s_carried_row_names_its_redaction_s_actor(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redaction by `team|alice` of a fact a profile was built from also marked the
    profile's version, which no row names: the apply's row of it names the actor the
    fact's row names, of the same call."""
    from server.cli import restore_carry
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    _quiet_workers(monkeypatch)
    o = _Org(control_plane_url, mint_test_token)
    fact_key, card_key = f"fact-{uuid.uuid4().hex[:8]}", f"card-{uuid.uuid4().hex[:8]}"
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    fk = {"agent": "a", "user_id": "u", "memory_key": fact_key}
    fact = await o.call("memory.set", {**fk, "value": f"the fact: {_HEAD_SECRET}"})
    card = {"agent": "-", "user_id": "u", "memory_key": card_key, "memory_type": "profile"}
    card |= {"value": f"the card says {_HEAD_SECRET}"}
    await o.call("memory.set", card | {"source_trace": f"profile.fold:card:{fact['memory_id']}"})
    await o.set("u", fact_key, "the second fact")
    scrub = {"memory_id": fact["memory_id"], "version": str(fact["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub | {"redacted_by": "team|alice"}))["redacted"]
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            record, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0, out
    actors = ch_client.query(
        "SELECT JSONExtractString(subject, 'redacted_by') FROM loom.audit_log "
        "WHERE org = {o:String} AND event_type = 'memory.redact' "
        "AND JSONExtractBool(subject, 'restore_carry')",
        settings=_SEQUENTIAL,
        parameters={"o": o.org},
    ).result_rows
    assert len(actors) == 2 and {a for (a,) in actors} == {"team|alice"}, (actors, out)


async def test_a_redaction_of_a_decision_s_version_a_split_backup_lacks_deletes_its_record(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backup copied the memory tables before a decision was recorded, and the record
    tables once it was. After the backup the store revised the decision's row without a
    new record and redacted the version it was recorded with, which deleted the record.
    The copy holds the record and not the version: the apply deletes it, matched by the
    key's history the record carries, and `memory.record.history` no longer serves it; the
    dry run leaves it, and a second apply finds the version redacted. A record of that
    copy carries the redaction and the record's schema, and its apply to another restore
    of the backup deletes the record too."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    early = ("memory", "memory_versions")
    backup = {t: _rows(ch_client, o.org, t) for t in early}  # before the decision
    fields = {
        "category": "storage",
        "scenario": f"which store holds {_HEAD_SECRET}",
        "reasoning": "a single table fits the read path",
        "outcome": "a single table",
        "alternatives": ["one table per tenant"],
    }
    written = await o.call("decision.record", {"agent": "decider", **fields})
    key, record_id = written["memory_key"], written["record_id"]
    records = (
        "memory_records",
        "memory_record_versions",
        "memory_record_fields",
        "memory_record_conflicts",
    )
    backup |= {t: _rows(ch_client, o.org, t) for t in (*_TABLES, *records) if t not in early}
    ended = datetime.now(UTC)
    rows = (await o.call("memory.history", {"agent": "decider", "memory_key": key}))["rows"]
    first = min(rows, key=lambda r: int(r["version"]))
    async with httpx.AsyncClient(base_url=o.url, timeout=60) as c:
        body = {"org": o.org, "memory_id": first["memory_id"], "value": "moved to a view"}
        revised = await c.post("/v1/memory.update_by_id", json=body, headers=o.headers)
    assert revised.status_code == 200, revised.text
    scrub = {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"}
    assert (await o.call("memory.redact", scrub))["records_deleted"] == 1

    async def record_history() -> list[Any]:
        rows = await o.call("memory.record.history", {"record_id": record_id})
        return list(rows["rows"])

    assert await record_history() == []
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, held in backup.items():
        _put_back(ch_client, o.org, t, held.result_rows, held.column_names)
    assert await record_history()
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f" {first['memory_id']} v{first['version']}" in x]
        statuses.append(line.split(": ", 1)[1])
        assert bool(await record_history()) is not apply, out
    cleared = "only the rows its key and text select: the copy does not hold the version"
    skipped = "skipped: redacted in the copy"
    assert statuses == [f"would issue, {cleared}", f"issued, {cleared}", skipped]
    # A record of the applied copy names the version, which the apply kept in its history
    # with the schema of its record: its apply to another restore deletes the record too.
    second = tmp_path / "second.jsonl"
    assert await restore_carry.export(store, second, orgs={o.org}) == 0
    for t, held in backup.items():
        _put_back(ch_client, o.org, t, held.result_rows, held.column_names)
    assert await record_history()
    with pipeline_actor(cli_actor("restore-carry")):
        rc = await restore_carry.apply_record(
            second, point, apply=True, ch=store, backup_end=ended, orgs={o.org}
        )
    out = capsys.readouterr().out
    assert rc == 0 and f"issued, {cleared}" in out, out
    assert await record_history() == [], out


@pytest.mark.parametrize("older", ["kept", "redacted"])
async def test_a_split_backup_s_chunks_of_a_version_it_lacks_go_under_an_older_head(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    older: str,
) -> None:
    """The backup copied the memory tables while an older head served the key, and the
    chunk table once a long version was written after it: the copy holds that version's
    chunks live, and not the version. After the backup the store replaced it with another
    long value and redacted it, which purged its chunks, and may have redacted a version
    from before the older head too. The apply judges the key's memory.set chunks by the
    copy's heads, not by the chunks the copy holds live: the version's entry purges its
    chunks, or the redaction call of that earlier version, which the copy holds, does
    before it, which the dry run counts and leaves; the apply keeps the version's history
    row, and a second apply finds the version redacted."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"chunked-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    earlier = await o.call("memory.set", {**k, "value": "an earlier value"})
    await o.call("memory.set", {**k, "value": "the older head"})
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}  # the older head

    def long(head: str) -> str:  # longer than a search row's excerpt: it is chunked
        return f"{head} " + " ".join(f"note {i}" for i in range(400))

    first = await o.call("memory.set", {**k, "value": long(f"the first head: {_HEAD_SECRET}.")})
    chunks = (
        "SELECT count() FROM loom.memory_chunks WHERE org = {o:String} "
        "AND parent_memory_key = {k:String} AND position(content, {s:String}) > 0"
    )

    def held() -> int:
        return _count(ch_client, chunks, o.org, k=key, s=_HEAD_SECRET)

    assert held()
    backup["memory_chunks"] = _rows(ch_client, o.org, "memory_chunks")  # copied later
    ended = datetime.now(UTC)
    await o.call("memory.set", {**k, "value": long("the second head.")})
    redacted = [earlier, first] if older == "redacted" else [first]
    for r in redacted:
        scrub = {"memory_id": r["memory_id"], "version": str(r["version"]), "reason": "leak"}
        assert (await o.call("memory.redact", scrub))["redacted"]
    assert not held()  # the store's redaction purged them
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    copied = held()
    assert copied and await o.served("u", key)
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        (line,) = [x for x in out.splitlines() if f" {first['memory_id']} v{first['version']}" in x]
        statuses.append(line.split(": ", 1)[1])
        assert held() == (0 if apply else copied), out
    # The apply kept the version's row, which the next finds redacted; when the earlier
    # version's call took the rows, in the dry run as in the apply, that row alone.
    taken = "only the rows its key and text select: the copy does not hold the version"
    if older != "kept":
        taken = restore_carry._ROW_ONLY
    kept = "skipped: redacted in the copy"
    assert statuses == [f"would issue, {taken}", f"issued, {taken}", kept]


def _also_in_shadow(
    ch_sync: Any, org: str, ns: str, key: str, *, step: int, label_set_id: int = 0
) -> None:
    """The live heads of `key` under `ns` copied under its derived shadow, each at its
    version moved by `step`: the two live versions of a key under the two names that a
    rollback can leave (docs/architecture/labels.md). The copy keeps its writer, which a
    delete of its own row is served whatever label the row carries, and names the label
    set `label_set_id`, none by default."""
    from server.core import naming

    ch_sync.command(
        "INSERT INTO loom.memory SELECT * REPLACE ({shadow:String} AS namespace, "
        "generateUUIDv4() AS memory_id, toUInt64(toInt64(version) + {step:Int64}) AS version, "
        "[{entry:String}] AS input_namespaces, {label:UInt64} AS label_set_id) "
        "FROM (SELECT * FROM loom.memory FINAL "
        "WHERE org = {o:String} AND namespace = {ns:String} AND memory_key = {k:String} "
        "AND tombstoned_at IS NULL)",
        parameters={
            "o": org,
            "ns": ns,
            "k": key,
            "shadow": naming.shadow_of(ns),
            "step": step,
            "entry": f"{ns}-source#0",
            "label": label_set_id,
        },
        settings=_SEQUENTIAL,
    )


_SKIPPED = "skipped: deleted in the copy"


def _writers(ch_sync: Any, org: str, ns: str, key: str, where: str) -> list[tuple[str, str]]:
    """The writer and the source class each history row of `key` under `ns` that matches
    `where` names, each pair once."""
    rows = ch_sync.query(
        "SELECT DISTINCT actor, source_class FROM loom.memory_versions WHERE org = {o:String} "
        f"AND namespace = {{ns:String}} AND memory_key = {{k:String}} AND {where}",
        settings=_SEQUENTIAL,
        parameters={"o": org, "ns": ns, "k": key},
    ).result_rows
    return [(str(a), str(c)) for a, c in rows]


def _live_names(ch_sync: Any, org: str, key: str) -> list[str]:
    """The names `key` holds a live version under, sorted."""
    rows = ch_sync.query(
        "SELECT namespace FROM loom.memory FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL ORDER BY namespace",
        settings=_SEQUENTIAL,
        parameters={"o": org, "k": key},
    ).result_rows
    return [str(r[0]) for r in rows]


@pytest.mark.parametrize("served", ["the shadow's", "the target's", "the target's, not copied"])
async def test_a_delete_of_a_key_held_under_both_names_leaves_neither_live(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    served: str,
) -> None:
    """The backup holds a key live under a namespace and under its derived shadow, as a
    rollback can leave it. After the backup a memory.delete tombstones the version it is
    served, under the shadow or the target, and the one under the other name with it. Its
    call, whose audit row is under the target, proves the served version's tombstone
    under either name, and the apply leaves neither version live in the copy, nor does an
    apply of a record of that applied copy to another restore of the backup. So too when
    the backup copied the memory tables before the target's version was written, and its
    search rows after: the copy holds the shadow's version alone, and the tombstone the
    apply keeps of the target's names that version's writer and class as the store's does."""
    from server.cli import restore_carry
    from server.core import instances, naming
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"paired-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    await o.set("u", key, _DELETED)
    shadow = served == "the shadow's"
    _also_in_shadow(ch_client, o.org, o.ns, key, step=1 if shadow else -1)
    both = sorted([o.ns, naming.shadow_of(o.ns)])
    assert _live_names(ch_client, o.org, key) == both
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    copied = both
    if served.endswith("not copied"):
        copied = [naming.shadow_of(o.ns)]
        for t in ("memory", "memory_versions"):
            cols = backup[t].column_names
            at = (cols.index("namespace"), cols.index("memory_key"))
            kept = [r for r in backup[t].result_rows if (r[at[0]], r[at[1]]) != (o.ns, key)]
            backup[t] = SimpleNamespace(result_rows=kept, column_names=cols)
    ended = datetime.now(UTC)
    assert (await o.call("memory.delete", k))["tombstoned"]
    assert _live_names(ch_client, o.org, key) == []  # the store's delete took both
    ((actor, source_class),) = wrote = _writers(
        ch_client, o.org, o.ns, key, "tombstoned_at IS NOT NULL"
    )
    assert actor and source_class
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))

    def deletes(path: Path) -> list[dict[str, Any]]:
        entries = [json.loads(x) for x in path.read_text().splitlines()[1:]]
        return [e for e in entries if e["kind"] == "memory_delete" and e["memory_key"] == key]

    async def applied(path: Path) -> list[list[str]]:
        assert await restore_carry.export(store, path, orgs={o.org}) == 0
        for t, rows in backup.items():
            _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
        assert _live_names(ch_client, o.org, key) == copied
        statuses = []
        for apply in (False, True, True):
            with pipeline_actor(cli_actor("restore-carry")):
                rc = await restore_carry.apply_record(
                    path, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
                )
            out = capsys.readouterr().out
            assert rc == 0, out
            assert _live_names(ch_client, o.org, key) == ([] if apply else copied), out
            if apply:
                gone = _writers(ch_client, o.org, o.ns, key, "tombstoned_at IS NOT NULL")
                assert gone == wrote, out
            # The target's version is served; the shadow's only to a reader of its label.
            assert await o.served("u", key) is (not apply and copied == both), out
            lines = [x for x in out.splitlines() if f"memory_delete {o.org}/" in x]
            statuses.append([x.split(": ", 1)[1] for x in lines])
        return statuses

    first = await applied(tmp_path / "carry.jsonl")
    # One audit row for each key it tombstoned, of two applies.
    audited = ch_client.query(
        "SELECT JSONExtractString(subject, 'namespace') FROM loom.audit_log "
        "WHERE org = {o:String} AND event_type = 'memory.delete' "
        "AND JSONExtractBool(subject, 'restore_carry') "
        "AND JSONExtractString(subject, 'memory_key') = {k:String} ORDER BY 1",
        settings=_SEQUENTIAL,
        parameters={"o": o.org, "k": key},
    ).result_rows
    assert [str(r[0]) for r in audited] == copied
    named = naming.shadow_of(o.ns) if shadow else o.ns
    (entry,) = deletes(tmp_path / "carry.jsonl")
    assert (entry["namespace"], entry.get("unproven")) == (named, None), entry
    paired = restore_carry._OTHER_NAME
    if copied == both:
        assert first == [[f"would issue, and {paired}"], [f"issued, and {paired}"], [_SKIPPED]]
    else:  # the target's search rows go, as a delete of a key the copy lacks retires them
        rows = f"{restore_carry._DERIVED_ROWS}, and {paired}"
        done = "skipped: the copy does not hold the key"
        assert first == [[f"would issue, {rows}"], [f"issued, {rows}"], [done]]
    # The apply's tombstone under the other name is a delete of that key of its own.
    again = await applied(tmp_path / "again.jsonl")
    assert sorted(e["namespace"] for e in deletes(tmp_path / "again.jsonl")) == both
    if copied == both:
        assert again == [["would issue"] * 2, ["issued"] * 2, [_SKIPPED] * 2]


def _search_rows_in_shadow(ch_sync: Any, org: str, ns: str, key: str) -> None:
    """The live search rows of `key` under `ns` copied under its derived shadow, a version
    above: those of the copy `_also_in_shadow` made there."""
    from server.core import naming

    ch_sync.command(
        "INSERT INTO loom.memory_embeddings SELECT * REPLACE ({shadow:String} AS namespace, "
        "version + 1 AS version) FROM (SELECT * FROM loom.memory_embeddings FINAL "
        "WHERE org = {o:String} AND namespace = {ns:String} AND memory_key = {k:String} "
        "AND tombstoned_at IS NULL)",
        parameters={"o": org, "ns": ns, "k": key, "shadow": naming.shadow_of(ns)},
        settings=_SEQUENTIAL,
    )


async def test_a_summary_stored_in_the_shadow_keeps_no_live_search_row_of_a_deleted_source(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summary built from a key is held under the namespace and under its derived
    shadow. A delete of the key judges the summaries built from it under both names, and
    tombstones both. The backup copied the search rows before the delete and the memory
    tables after: the apply retires the live search rows of the summary under both names,
    as the store's tombstones retired them."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key, summary = f"source-{uuid.uuid4().hex[:8]}", f"summary-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    await o.call("memory.set", {**k, "value": _DELETED})
    built = {"value": "a summary of the vault", "tags": ["consolidated", f"src:{key}"]}
    await o.call("memory.set", {**k, "memory_key": summary, **built})
    _also_in_shadow(ch_client, o.org, o.ns, summary, step=1)
    _search_rows_in_shadow(ch_client, o.org, o.ns, summary)
    searched = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, searched, o.org, k=summary) == 2
    backup = {"memory_embeddings": _rows(ch_client, o.org, "memory_embeddings")}
    assert (await o.call("memory.delete", k))["tombstoned"]
    assert _live_names(ch_client, o.org, summary) == []  # judged under both names
    assert _count(ch_client, searched, o.org, k=summary) == 0
    backup |= {t: _rows(ch_client, o.org, t) for t in _TABLES if t not in backup}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, searched, o.org, k=summary) == 2
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert _count(ch_client, searched, o.org, k=summary) == (0 if apply else 2), out


async def test_a_carried_delete_of_a_decision_in_the_shadow_closes_its_record(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision's record is written under the namespace, its row also under the
    derived shadow. The backup copied the memory tables before the decision and the record
    tables after it; the store then deleted the decision, which closed its record under
    the namespace. The apply closes that record too, read under the target whatever name
    the deleted row is stored under."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.decision_scope import decision_key
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    fields = {
        "category": "storage",
        "scenario": f"which store holds the ledger {uuid.uuid4().hex[:8]}",
        "reasoning": "a single table fits the read path",
        "outcome": "a single table",
        "alternatives": ["one table per tenant"],
    }
    key = decision_key(fields["category"], fields["scenario"])
    k = {"agent": "decider", "user_id": "-", "memory_key": key}
    records = (
        "memory_records",
        "memory_record_versions",
        "memory_record_fields",
        "memory_record_conflicts",
    )
    active = (
        "SELECT count() FROM loom.memory_records FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND status = 'active' AND tombstoned_at IS NULL"
    )
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    memory = ("memory", "memory_versions", "memory_embeddings")
    backup = {t: _rows(ch_client, o.org, t) for t in memory}  # before the decision
    await o.call("decision.record", {"agent": "decider", **fields})
    _also_in_shadow(ch_client, o.org, o.ns, key, step=1)  # the version its writer is served
    # The shadow's alone: a writer's live row of the kind under the namespace keeps the
    # record (`tombstone_kind_records`).
    ch_client.command(
        "DELETE FROM loom.memory WHERE org = {o:String} AND namespace = {ns:String} "
        "AND memory_key = {k:String}",
        parameters={"o": o.org, "ns": o.ns, "k": key},
    )
    backup |= {t: _rows(ch_client, o.org, t) for t in records}
    assert _count(ch_client, active, o.org, k=key) == 1
    assert (await o.call("memory.delete", k))["tombstoned"]
    assert _count(ch_client, active, o.org, k=key) == 0  # the store's delete closed it
    backup |= {t: _rows(ch_client, o.org, t) for t in _TABLES if t not in backup}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, active, o.org, k=key) == 1
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert _count(ch_client, active, o.org, k=key) == (0 if apply else 1), out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/" in x]
        statuses.append(line.split(": ", 1)[1])
    rows = restore_carry._DERIVED_ROWS
    done = "skipped: the copy does not hold the key"
    assert statuses == [f"would issue, {rows}", f"issued, {rows}", done]


async def test_a_carried_sweep_of_a_decision_in_the_shadow_closes_what_the_store_s_did(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blacklist sweep closes the records of a swept row's kind under the key's target
    (`tombstone_cascade_by_ids`), where a decision's record is written whichever name its
    row is stored under. A decision whose row is held under the derived shadow alone is
    swept after the backup: the apply tombstones the row and closes the record, as the
    store's sweep did."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.decision_scope import decision_key
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    own = f"sweptshadow{uuid.uuid4().hex[:8]}"
    fields = {
        "category": "storage",
        "scenario": f"which store holds the {own} ledger",
        "reasoning": "a single table fits the read path",
        "outcome": "a single table",
        "alternatives": ["one table per tenant"],
    }
    key = decision_key(fields["category"], fields["scenario"])
    await o.call("decision.record", {"agent": "decider", **fields})
    _also_in_shadow(ch_client, o.org, o.ns, key, step=1)
    ch_client.command(
        "DELETE FROM loom.memory WHERE org = {o:String} AND namespace = {ns:String} "
        "AND memory_key = {k:String}",
        parameters={"o": o.org, "ns": o.ns, "k": key},
    )
    records = (
        "memory_records",
        "memory_record_versions",
        "memory_record_fields",
        "memory_record_conflicts",
    )
    active = (
        "SELECT count() FROM loom.memory_records FINAL WHERE org = {o:String} "
        "AND memory_key = {k:String} AND status = 'active' AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, active, o.org, k=key) == 1
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    backup = {t: _rows(ch_client, o.org, t) for t in (*_TABLES, *records)}
    ended = datetime.now(UTC)
    swept = await o.call("blacklist.add", {"pattern": own, "reason": "r", "sweep": True})
    assert _live_names(ch_client, o.org, key) == [], swept  # the store's sweep took the row
    assert _count(ch_client, active, o.org, k=key) == 0  # and closed its record
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _count(ch_client, active, o.org, k=key) == 1
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert _live_names(ch_client, o.org, key) == ([] if apply else [f"{o.ns}~derived"]), out
        assert _count(ch_client, active, o.org, k=key) == (0 if apply else 1), out


@pytest.mark.parametrize("held", ["the store's tombstone", "no row"])
async def test_a_split_backup_s_search_rows_of_the_other_name_s_deleted_version_go(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    held: str,
) -> None:
    """A key is live under a namespace and under its derived shadow, as a rollback can
    leave it, and a memory.delete is served the shadow's version and tombstones the
    namespace's with it, retiring its search rows. The backup copied the search rows
    before the delete and the memory tables after: the copy holds the store's tombstone of
    the namespace's version, or no row of it, beside its live search rows. The apply
    retires them, within the delete's bound, as the delete retired them."""
    from server.cli import restore_carry
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"paired-{uuid.uuid4().hex[:8]}"
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    await o.set("u", key, _DELETED)
    _also_in_shadow(ch_client, o.org, o.ns, key, step=1)  # the version the delete is served
    searched = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND namespace = {ns:String} AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )
    assert _count(ch_client, searched, o.org, ns=o.ns, k=key)
    backup = {"memory_embeddings": _rows(ch_client, o.org, "memory_embeddings")}
    assert (await o.call("memory.delete", k))["tombstoned"]
    assert _live_names(ch_client, o.org, key) == []
    assert not _count(ch_client, searched, o.org, ns=o.ns, k=key)  # the delete retired them
    backup |= {t: _rows(ch_client, o.org, t) for t in _TABLES if t not in backup}
    if held == "no row":
        for t in ("memory", "memory_versions"):
            cols = backup[t].column_names
            at = (cols.index("namespace"), cols.index("memory_key"))
            kept = [r for r in backup[t].result_rows if (r[at[0]], r[at[1]]) != (o.ns, key)]
            backup[t] = SimpleNamespace(result_rows=kept, column_names=cols)
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    copied = _count(ch_client, searched, o.org, ns=o.ns, k=key)
    assert copied
    statuses = []
    for apply in (False, True, True):
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert _live_names(ch_client, o.org, key) == [], out
        assert _count(ch_client, searched, o.org, ns=o.ns, k=key) == (0 if apply else copied), out
        (line,) = [x for x in out.splitlines() if f"memory_delete {o.org}/" in x]
        statuses.append(line.split(": ", 1)[1])
    rows = f"only {restore_carry._OTHER_ROWS}; skipped: deleted in the copy"
    assert statuses == [f"would issue, {rows}", f"issued, {rows}", "skipped: deleted in the copy"]


@pytest.mark.parametrize(
    ("split", "earlier"),
    [(False, False), (True, False), (True, True)],
    ids=["whole backup", "split backup", "split backup, the key deleted before"],
)
async def test_a_version_a_delete_served_nobody_is_named_or_its_search_rows_go(
    control_plane_url: str,
    mint_test_token: Any,
    store: Any,
    ch_client: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    split: bool,
    earlier: bool,
) -> None:
    """A delete of a version its caller is not served, as `memory.delete_unreadable` makes,
    records no refusal and its call names no key. A copy from before it serves the key
    again: each apply names it and exits 3, until the operator deletes it. A backup that
    copied the search rows before the delete and the memory tables after holds the store's
    tombstone beside them: the apply retires them, as the delete did, those of a value
    written after an `earlier` delete of the key too, whose own carry leaves them. A
    `memory.restore` undoes such a delete, so an export after it holds none."""
    import server.memory.store as memory_repo
    from server.cli import restore_carry
    from server.core import ch as core_ch
    from server.core import instances
    from server.knowledge.store import connected_accounts
    from server.memory.app import handlers
    from server.memory.domain.provenance import cli_actor, pipeline_actor

    async def no_worker_ran(ch: Any = None) -> int:
        return 0

    async def none_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
    monkeypatch.setattr(instances, "read_live", none_live)
    o = _Org(control_plane_url, mint_test_token)
    key = f"unserved-{uuid.uuid4().hex[:8]}"
    await o.set("u", key, "The ferry to the island leaves at nine." if earlier else _DELETED)
    searched = (
        "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND namespace = {ns:String} AND memory_key = {k:String} AND tombstoned_at IS NULL"
    )
    point = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1.1)  # the backup starts after the point's second
    k = {"agent": "a", "user_id": "u", "memory_key": key}
    if earlier:
        assert (await o.call("memory.delete", k))["tombstoned"]
        await o.set("u", key, _DELETED)
    assert _count(ch_client, searched, o.org, ns=o.ns, k=key)
    before = {t: _rows(ch_client, o.org, t) for t in _TABLES}
    identity = (o.org, o.ns, "a", "u", "-", key)
    monkeypatch.setattr(core_ch, "get_client", lambda: store)
    monkeypatch.setattr(handlers, "get_client", lambda: store)
    (row,) = (await memory_repo.memory_rows_by_identity_keys([identity], ch=store)).values()
    assert await handlers.delete_unread_row(row)
    assert _live_names(ch_client, o.org, key) == []
    assert not _count(ch_client, searched, o.org, ns=o.ns, k=key)
    kept = {"memory_embeddings"} if split else set(before)
    backup = {t: before[t] if t in kept else _rows(ch_client, o.org, t) for t in before}
    ended = datetime.now(UTC)
    _proved(monkeypatch, datetime.now(UTC) - timedelta(days=30))
    record = tmp_path / "carry.jsonl"
    assert await restore_carry.export(store, record, orgs={o.org}) == 0

    def carried(path: Path) -> list[tuple[str, str]]:
        entries = (json.loads(x) for x in path.read_text().splitlines()[1:-1])
        return sorted((e["kind"], e["memory_key"]) for e in entries if e["kind"] != "refusal")

    deletes = [("memory_delete", key)] if earlier else []
    assert carried(record) == [*deletes, (restore_carry.UNSERVED, key)]
    assert (await o.call("memory.restore", k))["restored"]
    undone = tmp_path / "undone.jsonl"
    assert await restore_carry.export(store, undone, orgs={o.org}) == 0
    assert carried(undone) == deletes
    for t, rows in backup.items():
        _put_back(ch_client, o.org, t, rows.result_rows, rows.column_names)
    assert _live_names(ch_client, o.org, key) == ([] if split else [o.ns])
    assert _count(ch_client, searched, o.org, ns=o.ns, k=key)

    async def applied(*, apply: bool = True) -> tuple[int, str]:
        with pipeline_actor(cli_actor("restore-carry")):
            rc = await restore_carry.apply_record(
                record, point, apply=apply, ch=store, backup_end=ended, orgs={o.org}
            )
        out = capsys.readouterr().out
        (line,) = [x for x in out.splitlines() if f"{restore_carry.UNSERVED} {o.org}/" in x]
        return rc, line.split(": ", 1)[1]

    done = (0, "skipped: deleted in the copy")
    if split:
        rows = restore_carry._DELETED_ROWS
        assert await applied(apply=False) == (0, f"would issue, {rows}")
        assert _count(ch_client, searched, o.org, ns=o.ns, k=key)
        assert await applied() == (0, f"issued, {rows}")
    else:
        for apply in (False, True):
            rc, status = await applied(apply=apply)
            assert rc == 3, status
            assert status.startswith("not carried: a delete removed this version"), status
            assert await o.served("u", key)
        assert (await o.call("memory.delete", k))["tombstoned"]
    assert not _count(ch_client, searched, o.org, ns=o.ns, k=key)
    assert await applied() == done

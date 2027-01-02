"""`loom restore-carry`: the export writes the record a restore would lose, owner-only and
without memory values; the apply issues again in the restored copy each entry from the
point on, after reading what the copy holds, and refuses what it cannot run."""

from __future__ import annotations

import asyncio
import json
import re
import stat
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import app, restore_carry
from server.cli._apply import APPLY_HINT
from server.core.past_time import CLOCK_MARGIN_S
from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S
from server.erasure.app.saga_steps import USER_STEPS, authority_steps
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store.census import STEP_ONLY_TABLES
from server.memory.app.curation import REASON_MAX, REDACTED_BY_MAX
from server.memory.domain.delete_marks import Removed
from server.memory.domain.provenance import cli_actor, pipeline_actor
from server.memory.store.change_requests import KeptAsks
from server.storage.audit_retention import LANDED, SEEN
from tests.unit.ch_fake import Answer, RecordingCH

DEPLOYMENT = "d-1"
SECRET = "the vault code is 4417"
# A person hash and the hashes of the spellings a user's saga pinned
# (`saga_steps.pin_person_hashes`): its user id's alone, which a copy's directory ties.
PINNED = "c" * 64
SPELLED = [person_hash("o", "form", "u1")]
ADDRESSED = [person_hash("o", "form", "u1@acme.com")]
NAMING = sorted([*SPELLED, person_hash("o", "form", "u1@alias.example")])
NOW = datetime.now(UTC).replace(microsecond=0)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
POINT = NOW - timedelta(hours=2)
BEFORE = POINT - timedelta(minutes=10)
AFTER = POINT + timedelta(minutes=5)
# How long after a redaction's end a change request may be asked that it deleted.
_ASKED_MARGIN = timedelta(seconds=LEDGER_CLOCK_MARGIN_S + 1)
# The first reconcile pass's proof of the audit log's TTL, long before the tests' points.
PROVED = NOW - timedelta(days=400)


def _iso(at: datetime) -> str:
    return at.isoformat()


def _ch_user_steps() -> list[str]:
    """Every step a user erasure's run takes under the ClickHouse authority: a checkpoint
    naming them all is one such a run writes. One that completed before the backup's end
    runs again only past those that change rows no census counts (`_held_since`)."""
    return sorted(name for name, _ in authority_steps(USER_STEPS))


def _authority(ch: RecordingCH, deployment: str = DEPLOYMENT) -> RecordingCH:
    row = {"authority": "clickhouse", "epoch": 1, "deployment_id": deployment}
    ch.on("FROM loom.storage_authority", [row]).on("FROM loom.worker_status", [{"n": 0}])
    return ch.on("HAVING last_stopped = 0", [])  # no process beats


@pytest.fixture(autouse=True)
def _clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg
    from server.settings import settings

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")


# --------------------------------------------------------------------------- export


def _unanswered(ts: str) -> list[Any]:
    """A `_DELETE_CALLS` call at `ts` whose audit row names no answer, an older build's."""
    return [f"{ts}.000", False, False, "0", "", ""]


def _ms(at: datetime) -> int:
    return (at - EPOCH) // timedelta(milliseconds=1)


def _after_beat(instances: Any) -> timedelta:
    """How long after an older build's last beat `receipts_from` falls: a live window while
    its beats failed and its shutdown drain. This build writes the start row of a session
    saga it requested before running it again."""
    window = instances.live_window_s() + instances.SHUTDOWN_DRAIN_BUDGET_S
    return timedelta(seconds=window)


def _change(
    at: datetime, step: str, after: int, before: int | None = None, held: int | None = None
) -> dict[str, Any]:
    """A row of the audit log's record of its retention changes (`audit_retention`)."""
    subject = {"table": "loom.audit_log", "step": step, "after_days": after}
    subject |= {"before_days": before, "held_days": held}
    return {"ms": _ms(at), "subject": json.dumps(subject)}


def _instances(
    ch: RecordingCH,
    older_build: timedelta | None = None,
    clock: list[datetime] | None = None,
    audit_days: int = 0,
    changes: list[dict[str, Any]] | None = None,
    audit_ttl: str | None = None,
) -> RecordingCH:
    """`ch` with the heartbeats' answer, the last beat of a process that wrote session
    receipts best effort (a build from the session scope's migration to the receipts')
    `older_build` before the server's clock as the store is built, by default none ever
    (the epoch), that clock, `clock[0]` when it is read (`NOW` by default), the audit log's
    installed TTL,
    `audit_days` (0 for none) or the clause `audit_ttl`, and the record of its retention
    changes, `changes`: by default a pass's proof of the installed days again an hour ago,
    after the first pass's at `PROVED` for a log kept for good."""
    server = clock or [NOW]
    beat = server[0] - older_build if older_build is not None else EPOCH
    if changes is None:  # the first pass's proof, and one again an hour ago
        again = _change(NOW - timedelta(hours=1), LANDED, audit_days, held=audit_days)
        changes = [again] if audit_days else [_change(PROVED, SEEN, 0), again]
    ch.on("toUnixTimestamp64Milli(now64(3)) AS ms", lambda *_: [{"ms": _ms(server[0])}])
    ttl = f" TTL ts + toIntervalDay({audit_days})" if audit_days else ""
    ttl = f" TTL {audit_ttl}" if audit_ttl is not None else ttl
    engine = f"MergeTree ORDER BY (org, namespace, event_type, ts){ttl} SETTINGS x = 1"
    ch.on("SELECT engine_full FROM system.tables", [{"engine_full": engine}])
    ch.on("event_type = {event:String} ORDER BY ts", changes)
    return ch.on("WHERE schema_version <", [{"newest_ms": _ms(beat), "applied_s": 0}])


def _store(
    *,
    patterns: bool = True,
    tombstone: dict[str, Any] | None = None,
    sessions: Answer | None = None,
    started: Answer | None = None,
    states: dict[str, str] | None = None,
    audit_days: int = 0,
    older_build: timedelta | None = None,
    clock: list[datetime] | None = None,
    changes: list[dict[str, Any]] | None = None,
    audit_ttl: str | None = None,
    ledger: list[dict[str, Any]] | None = None,
    kept: Answer | None = None,
    records: Answer | None = None,
    calls: Answer | None = None,
    late: Answer | None = None,
    ledger_late: Answer | None = None,
    shared: Answer | None = None,
    unscrubbed: Answer | None = None,
    redactions: list[dict[str, Any]] | None = None,
    history: Answer | None = None,
    applied: Answer | None = None,
    unserved: Answer | None = None,
) -> RecordingCH:
    """A current store holding one removal of each kind and no running erasure; with
    `patterns` false, its blacklist read fails. `tombstone` overrides columns of the
    delete's; `sessions` are the audit rows of session erasures the ledger no longer holds,
    `started` those of sessions no receipt follows; `states` the directory's orgs that are
    not active; `audit_days` the audit log's installed retention; `older_build` how long ago
    a process of a build from the session scope's migration to the receipts' last beat (none
    ever, by default); `clock` the server's, and `changes` and `audit_ttl` the record of the
    audit log's retention changes and its clause (`_instances`); `ledger` the live ledger's
    rows after its one completed erasure; `kept` the heads an earlier apply kept with what
    it cleared beside their value; `records` the typed records of a redacted version's key
    (`kind_records`); `calls` the `memory.delete` calls that asked for its tombstones, its
    delete's by default (`_proofs`); `late` the receipts of erasures but a session's,
    `ledger_late` the completed ledger rows past the live ledger (`_late_erasures`),
    `shared` the shared copies that hold the scrubbed value (`_scrubbed_shared`) and
    `unscrubbed` those of a redacted key that do not (`_KEPT_SHARED`), `redactions`
    the redacted versions, each as columns over the one's by default, `history` the
    versions of their key (`key_versions`), `applied` the history rows an apply wrote
    of versions its copy lacked, and `unserved` the tombstones of versions a delete did not
    serve its caller (`_UNSERVED_DELETES`)."""
    ch = _instances(_authority(RecordingCH()), older_build, clock, audit_days, changes, audit_ttl)
    ch.on("FROM loom.org_directory", [{"org": o, "state": st} for o, st in (states or {}).items()])
    # The receipts' read joins the starts of the runs they name: routed first.
    ch.on("AS run_from", sessions or [])
    ch.on("completed_at AS last_at", ledger_late or [])
    ch.on("AS last_at", late or [])
    ch.on("event_type = 'erasure.started'", started or [])
    held = [
        {
            "id": "e-1",
            "org": "o",
            "scope_type": "user_id",
            "scope_value": "u1",
            "purge": True,
            "requester": "ops",
            "urgency": "normal",
            "mirror_marked": False,
            "requested_at": "1999-12-31T23:59:00Z",
            "status": "completed",
            "completed_at": "2000-01-01T00:00:00Z",
            "verified_at": "1999-12-31 23:59:30",
            # The person hashes and the hashes of its spellings, addresses and names its saga
            # pinned, beside a run's record of what it reached.
            "detail": json.dumps(
                {
                    "person_hashes": [PINNED],
                    "spelling_hashes": SPELLED,
                    "address_hashes": ADDRESSED,
                    "naming_hashes": NAMING,
                    "reach": {"mirrors": 1},
                }
            ),
        },
        *(ledger or []),
    ]
    ch.on(
        "FROM loom.erasure_requests FINAL WHERE requested_at",
        # The ledger read names its census `census_at` (`_ERASURES`).
        [{"census_at": r.get("verified_at"), **r} for r in held],
    )
    ch.on("SELECT DISTINCT org FROM (", [{"org": "o"}])
    ch.on(
        "AS fingerprints",
        [
            {
                "namespace": "n",
                "agent": "a",
                "user_id": "u1",
                "session_id": "-",
                "scope_kind": "identity",
                "scope_value": "n",
                "actor": "human:alice",
                "source_class": "derived",
                "created_at": "2000-01-01T00:00:00Z",
                "fingerprints": [["literal", 5, "b" * 64], ["value", 0, "a" * 64]],
            }
        ],
    )
    ch.on("source_trace = {unserved:String}", unserved or [])
    ch.on("content_sha256 IN ('', '0') AS scrubbed", [])
    ch.on("duplicate_of AS moved_to FROM loom.memory_versions", [])
    # The calls that asked for the tombstones: a `memory.delete` of the store's one.
    deleted = [{"namespace": "n", "user_id": "u1", "memory_key": "k1"}]
    deleted[0] |= {"agent": "a", "session_id": "-", "calls": [_unanswered("2000-01-01 00:00:01")]}
    ch.on("event_type = 'memory.delete'", calls if calls is not None else deleted)
    ch.on("event_type = 'memory.clear'", [])
    redacted = {
        "namespace": "n",
        "memory_id": "m-0",
        "version": 2,
        **_KEY,
        "memory_type": "semantic",  # no typed record
        "tags": [],
        "source_trace": "",
        "actor": "human:alice",
        "source_class": "asserted",
        "redaction_reason": "leak|human:erin",
        "redacted_at": "2000-01-01T00:00:00Z",
        "sha": "c" * 64,
        "head_sha": "c" * 64,
        "head_served": '"the head"',
        "head_quotes": "d" * 64,
        "head_terms": "f" * 64,
        # The store's `memory.redact` call that marked the version ended after it.
        "ended": 1,
        "ended_at": "2000-01-01 00:00:03.000",
        "asked_through": "",  # the store's own call names no bound of its change requests
        "redacted_by": "human:erin",  # the actor its row names
        "moved_to": "",
        "moved_at": 0,
        "head_version": 0,
    }
    # The change request rows the store holds on a redacted key: none.
    ch.on("toString(fingerprint) AS fp, requester", [])
    ch.on("HAVING NOT max(value = {redacted:String})", unscrubbed or [])
    # The history rows an apply wrote of versions its copy lacked, by default none.
    ch.on("AND startsWith(source_trace, {carried:String})", applied or [])
    ch.on(re.compile(r"AS red\s+FROM loom\.memory_versions\s+WHERE org"), history or [])
    ch.on("redacted_at IS NOT NULL", [redacted | r for r in (redactions or [{}])])
    ch.on("AS next_shared_version", shared or [])
    ch.on("JSONExtractString(subject, 'shared_source') AS source", [])
    ch.on("AS versions FROM (", [])
    ch.on("GROUP BY namespace, mid, v", kept or [])
    ch.on("FROM loom.memory_record_versions", records or [])
    ch.on(
        "FROM loom.memory_versions",
        [
            {
                "namespace": "n",
                "agent": "a",
                "user_id": "u1",
                "session_id": "-",
                "memory_key": "k1",
                "memory_id": "m-1",
                "version": 7,
                "swept": "",
                "tombstoned_at": "2000-01-01T00:00:00Z",
                "source_trace": "",
                "memory_type": "semantic",
                "sha": "a" * 64,
                "actor": "human:alice",
                "source_class": "asserted",
            }
            | (tombstone or {})
        ],
    )
    ch.on(
        "FROM loom.blacklist FINAL" if patterns else "never sent",
        [
            {
                "pattern_id": "p-1",
                "org": "*",
                "namespace": "*",
                "pattern": SECRET,
                "pattern_type": "substring",
                "scope": "global",
                "reason": "leak",
                "created_by": "human:bob",
                "created_at": "2000-01-01T00:00:00Z",
            }
        ],
    )
    ch.on(
        "AS ended_at FROM loom.namespace_grants FINAL WHERE",
        [
            {
                "org": "o",
                "namespace": "n",
                "subject": "carol",
                "ended_at": "2000-01-01T00:00:00Z",
            }
        ],
    )
    return ch


def test_the_export_writes_every_kind_owner_only_without_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.memory.domain.expire_reasons import ANONYMIZED_SHA, ANONYMIZED_VALUE

    out = tmp_path / "carry.jsonl"
    hidden = {"namespace": "n~derived", "agent": "a", "user_id": "u1", "session_id": "-"}
    hidden |= {"memory_key": "k2", "memory_id": "m-2", "version": 9, "memory_type": "semantic"}
    ch = _store(unserved=[hidden | {"tombstoned_at": "2000-01-01T00:00:00Z"}])
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    header, *entries = (json.loads(line) for line in out.read_text().splitlines())
    assert header["format"] == "loom-restore-carry" and header["version"] == 1
    assert header["deployment_id"] == DEPLOYMENT
    # The ledger's window on the server's clock, read once the scans ended.
    assert datetime.fromisoformat(header["erasures_from"]) == NOW - timedelta(days=89)
    *entries, end = entries
    assert end == {"kind": "end", "entries": 7}
    assert [e["kind"] for e in entries] == [
        "refusal",
        "memory_delete",
        "unserved_delete",
        "redaction",
        "blacklist",
        "erasure",
        "grant_revoke",
    ]
    assert all(e["at"] == "2000-01-01T00:00:00+00:00" for e in entries)
    refusal, delete, unserved, redaction, pattern, erasure, revoke = entries
    # A version a delete removed without serving it, by the trace its tombstone carries.
    assert unserved == {"kind": "unserved_delete", "at": delete["at"], "org": "o", **hidden}
    (read,) = ch.statements("source_trace = {unserved:String}")
    assert read.params["unserved"] == "deleted:label"
    assert redaction["memory_id"] == "m-0" and redaction["redaction_reason"] == "leak|human:erin"
    # The store's head serves the version's text, by its real hash.
    assert (redaction["head_keeps"], redaction["head_value"]) == (1, "")
    assert (redaction["head_quotes"], redaction["head_terms"]) == ("d" * 64, "f" * 64)
    assert redaction["ended_at"] == "2000-01-01T00:00:03+00:00"
    assert "head_sha" not in redaction and "head_served" not in redaction
    # Its key, by which the apply reaches the rows of its text in a copy without the
    # version.
    assert redaction["head_records"] == []
    assert {c: redaction[c] for c in _KEY} == _KEY
    # An expiry's anonymized row is no redaction: its marker value under the reason's prefix.
    (redactions,) = [
        st for st in ch.statements("redacted_at IS NOT NULL") if st.params.get("anonymized")
    ]
    assert redactions.params["anonymized"] == "expired:anonymize"
    assert redactions.params["anonymized_sha"] == ANONYMIZED_SHA
    assert redactions.params["anonymized_value"] == json.dumps(ANONYMIZED_VALUE)
    assert refusal["org"] == "o" and refusal["actor"] == "human:alice"
    assert refusal["fingerprints"] == [["literal", 5, "b" * 64], ["value", 0, "a" * 64]]
    assert delete["memory_key"] == "k1" and delete["version"] == 7
    # A blacklist sweep's tombstones, which record no refusal, are read too, by the read
    # of those that name no row and by the paged read of those that do.
    deletes = ch.statements("expire_reason, '') AS swept")
    assert sorted("AS moved_to" in d.sql for d in deletes) == [False, True]
    for read in deletes:
        assert read.params["sweep"] == "blacklist.sweep:"
        # And an apply's, which keeps the value of the older head it tombstoned, by its
        # trace; the unhashed read leaves those to these.
        assert read.params["carried"] == "restore-carry:"
        assert "startsWith(source_trace, {carried:String})" in read.sql
    (unhashed,) = ch.statements("content_sha256 IN ('', '0') AS scrubbed")
    assert unhashed.params["carried"] == "restore-carry:"
    assert "NOT startsWith(source_trace, {carried:String})" in unhashed.sql
    # And a sweep's, whatever its hash.
    assert unhashed.params["sweep"] == "blacklist.sweep:"
    assert "NOT startsWith(expire_reason, {sweep:String})" in unhashed.sql
    assert pattern["pattern_id"] == "p-1" and pattern["created_by"] == "human:bob"
    assert erasure["id"] == "e-1" and erasure["purge"] is True
    assert erasure["requested_at"] == "1999-12-31T23:59:00+00:00"
    assert set(erasure) == {"kind", "at", "id", "org", "scope_type", "scope_value"} | {
        "purge",
        "requester",
        "urgency",
        "mirror_marked",
        "requested_at",
        "first_at",
        "person_hashes",
        "spelling_hashes",
        "address_hashes",
        "naming_hashes",
    }
    # The pin its saga's steps and census keyed, and nothing else of the ledger's detail.
    assert (erasure["person_hashes"], erasure["spelling_hashes"]) == ([PINNED], SPELLED)
    assert (erasure["address_hashes"], erasure["naming_hashes"]) == (ADDRESSED, NAMING)
    assert "mirrors" not in out.read_text()
    assert erasure["first_at"] == erasure["at"]  # no receipt names an earlier completion
    assert set(revoke) == {"kind", "at", "org", "namespace", "subject"}
    assert revoke["subject"] == "carol"
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.strip().endswith(
        "erasure 1, memory_delete 1, unserved_delete 1, redaction 1, refusal 1, blacklist 1, "
        "grant_revoke 1, late_erasure 0"
    )


@pytest.mark.parametrize("status", ["queued", "in_progress", "failed"])
def test_the_export_refuses_an_erasure_that_has_not_completed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """Its refusals may be recorded and its deletes not, and a copy from before its
    request holds no ledger row to finish it from: an abandoned one too (`failed` past
    the recovery worker's attempts)."""
    running = _instances(_authority(RecordingCH()))
    row = {"id": "e-9", "org": "o", "scope_type": "user_id", "status": status}
    running.on("FROM loom.erasure_requests", [row])
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(running, out)) == 2
    assert not out.exists()
    err = capsys.readouterr().err
    assert f"erasures have not completed: e-9 (o user_id, {status})" in err
    assert "erasure-re-verify --resume" in err


def test_the_export_refuses_an_existing_file(tmp_path: Path) -> None:
    out = tmp_path / "carry.jsonl"
    out.write_text("kept")
    assert asyncio.run(restore_carry.export(_store(), out)) == 2
    assert out.read_text() == "kept"


def test_a_failed_export_leaves_no_partial_record(tmp_path: Path) -> None:
    out = tmp_path / "carry.jsonl"
    with pytest.raises(AssertionError, match="unrouted"):
        asyncio.run(restore_carry.export(_store(patterns=False), out))
    assert not out.exists()


def test_both_commands_refuse_under_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert app.main(["restore-carry", "export", "--out", str(tmp_path / "x")]) == 2
    point = ["--point", _iso(POINT), "--backup-end", _iso(POINT)]
    assert app.main(["restore-carry", "apply", "--file", str(tmp_path / "x"), *point]) == 2
    assert capsys.readouterr().err.count("loom reconcile") == 2
    assert not (tmp_path / "x").exists()


def test_both_commands_refuse_with_a_governance_journal_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With a journal store `loom reconcile` runs the removals again after a restore: an
    erasure its replay ran again is a checkpoint after the backup to an apply, which would
    refuse the copy. Neither command reads or writes the store."""
    from server.core import governance_journal_store

    monkeypatch.setattr(governance_journal_store, "configured", lambda: "bucket")
    assert app.main(["restore-carry", "export", "--out", str(tmp_path / "x")]) == 2
    point = ["--point", _iso(POINT), "--backup-end", _iso(POINT)]
    assert app.main(["restore-carry", "apply", "--file", str(tmp_path / "x"), *point]) == 2
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(object(), out)) == 2
    applied = restore_carry.apply_record(out, POINT, apply=True, ch=object(), backup_end=POINT)
    assert asyncio.run(applied) == 2
    assert capsys.readouterr().err.count("governance journal store") == 4
    assert not (tmp_path / "x").exists() and not out.exists()


def test_the_export_and_the_apply_refuse_under_the_postgres_authority_before_any_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under the Postgres authority the grants' head is a Postgres row: a caller past the
    commands' own refusal reads and writes nothing, and the apply's read of the ClickHouse
    grants, a step the apply runs, refuses too."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(object(), out)) == 2
    assert not out.exists()
    applied = restore_carry.apply_record(out, POINT, apply=True, ch=object(), backup_end=POINT)
    assert asyncio.run(applied) == 2
    assert capsys.readouterr().err.count("loom reconcile") == 2
    run = restore_carry._Apply(object(), False, POINT, "x", "t", NOW, POINT, POINT)
    grantee = {"org": "o", "namespace": "n", "subject": "s"}
    with pytest.raises(RuntimeError, match="loom reconcile"):
        asyncio.run(restore_carry._grant_heads(run, [grantee]))


def test_the_export_takes_when_an_older_builds_last_command_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--older-commands-stopped` reaches the export as a time; one that is no ISO 8601
    time, or later than now, which would refuse every point of the record once the store
    is restored, is refused before the store is read."""
    got: list[Any] = []

    async def export(ch: Any, out: Path, *, commands_stopped: datetime | None) -> int:
        got.append(commands_stopped)
        return 0

    monkeypatch.setattr(restore_carry, "export", export)
    monkeypatch.setattr(restore_carry, "run_connected", lambda run, **_: asyncio.run(run(None)))
    out = ["restore-carry", "export", "--out", str(tmp_path / "x")]
    assert app.main(out) == 0
    assert app.main([*out, "--older-commands-stopped", "2026-01-05T00:00:00"]) == 0
    assert app.main([*out, "--older-commands-stopped", "2026-01-05T05:30:00+05:30"]) == 0
    assert got == [None, datetime(2026, 1, 5, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC)]
    assert got[-1].utcoffset() == timedelta(0)  # the header's times are UTC
    assert app.main([*out, "--older-commands-stopped", "last week"]) == 2
    assert "'last week' is not an ISO 8601 time" in capsys.readouterr().err
    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert app.main([*out, "--older-commands-stopped", later]) == 2
    assert "is later than now" in capsys.readouterr().err
    assert len(got) == 3


# --------------------------------------------------------------------------- apply


def _record(
    tmp_path: Path,
    *entries: dict[str, Any],
    deployment: str = DEPLOYMENT,
    receipts_from: datetime = EPOCH,
) -> Path:
    path = tmp_path / "carry.jsonl"
    header = {
        "format": "loom-restore-carry",
        "version": 1,
        "deployment_id": deployment,
        "exported_at": _iso(NOW),
        "erasures_from": _iso(NOW - timedelta(days=89)),
        "sessions_from": _iso(EPOCH + timedelta(days=7)),
        "receipts_from": _iso(receipts_from),
    }
    end = {"kind": "end", "entries": len(entries)}
    lines = [header, *(_pinned(e) for e in entries), end]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def _decision(outcome: str) -> str:
    return json.dumps({"category": "c", "scenario": "s", "reasoning": "r", "outcome": outcome})


def _decision_sha(outcome: str) -> str:
    """The content hash of the row written with the record `_decision` names."""
    from server.core.hashing import sha256_value
    from server.memory.domain.decision_statement import memory_value

    return sha256_value(memory_value(json.loads(_decision(outcome))))


def _pinned(e: dict[str, Any]) -> dict[str, Any]:
    """The entry as the export writes it: only a user's erasure holds its spellings."""
    if e.get("scope_type", "user_id") == "user_id":
        return e
    return {k: v for k, v in e.items() if k not in restore_carry._SPELLING_PINS}


def _delete(at: datetime, key: str = "k1", version: int = 10) -> dict[str, Any]:
    return {
        "kind": "memory_delete",
        "at": _iso(at),
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": key,
        "memory_id": f"m-{key}",
        "version": version,
        "swept": "",
        "checked": None,
        "memory_type": "semantic",
        "actor": "human:alice",
        "source_class": "asserted",
    }


def _unserved(
    at: datetime, key: str = "k1", version: int = 9, namespace: str = "n~derived"
) -> dict[str, Any]:
    """An entry of the tombstone of a version a delete did not serve its caller."""
    who = ("org", "agent", "user_id", "session_id", "memory_key", "memory_id")
    delete = _delete(at, key, version)
    entry = {"kind": "unserved_delete", "at": delete["at"], "namespace": namespace}
    return entry | {c: delete[c] for c in who} | {"version": version, "memory_type": "semantic"}


def _refusal(at: datetime) -> dict[str, Any]:
    return {
        "kind": "refusal",
        "at": _iso(at),
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u1",
        "session_id": "-",
        "scope_kind": "identity",
        "scope_value": "n",
        "actor": "human:alice",
        "source_class": "derived",
        "fingerprints": [["value", 0, "a" * 64], ["literal", 5, "b" * 64]],
    }


def _pattern(at: datetime) -> dict[str, Any]:
    return {
        "kind": "blacklist",
        "at": _iso(at),
        "pattern_id": "00000000-0000-0000-0000-0000000000b1",
        "org": "o",
        "namespace": "n",
        "pattern": SECRET,
        "pattern_type": "substring",
        "scope": "namespace",
        "reason": "leak",
        "created_by": "human:bob",
    }


def _erasure(at: datetime, erasure_id: str = "00000000-0000-0000-0000-0000000000e1") -> Any:
    return {
        "kind": "erasure",
        "at": _iso(at),
        "id": erasure_id,
        "org": "o",
        "scope_type": "user_id",
        "scope_value": "u1",
        "purge": True,
        "requester": "ops",
        "urgency": "normal",
        "actor": "human:dave",
        "mirror_marked": False,
        "requested_at": _iso(at - timedelta(seconds=30)),
        "first_at": _iso(at),
        "spelling_hashes": SPELLED,
        "address_hashes": [],
        "naming_hashes": SPELLED,
    }


def _redaction(at: datetime) -> dict[str, Any]:
    return {
        "kind": "redaction",
        "at": _iso(at),
        "org": "o",
        "namespace": "n",
        "memory_id": "00000000-0000-0000-0000-0000000000a1",
        "version": 4,
        "agent": "a",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": "k",
        "actor": "human:alice",
        "source_class": "asserted",
        "redaction_reason": "leak|human:erin",
        "sha": "c" * 64,
        "head_keeps": 0,
        "head_value": "",
        "head_quotes": "",
        "head_terms": "",
        "ended_at": "",
        "head_records": [],
    }


# A copy's head that holds nothing beside its value, as the copy's heads read gives it.
_NOTHING_BESIDE = {"holds_quotes": 0, "holds_terms": 0, "quotes": "", "terms": ""}
# A redacted version's key, less its org and namespace.
_KEY = {"agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k"}


def _revoke(at: datetime) -> dict[str, Any]:
    return {
        "kind": "grant_revoke",
        "at": _iso(at),
        "org": "o",
        "namespace": "n",
        "subject": "carol",
    }


class _Copy:
    """The restored copy's reads and the in-process issuers, recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, ch: RecordingCH) -> None:
        import server.memory.store as memory_repo
        from server.auth import alias_rows, aliases
        from server.code.app.index import repo_registry
        from server.erasure.app import saga
        from server.erasure.store import census
        from server.identity.app import grants
        from server.knowledge.store import connected_accounts
        from server.memory.app import blacklist, curation, entity_key, handlers
        from server.memory.app.provenance import writer_actor
        from server.memory.store import refusals
        from server.observability import audit

        self.ch = ch
        self.issued: list[tuple[str, Any]] = []
        self.audits: list[tuple[str, dict[str, Any]]] = []
        # The copy's heads by key, under the record's namespaces, and under their derived
        # shadows.
        self.heads: dict[str, Any] = {}
        self.shadowed: dict[str, Any] = {}
        self.held: set[tuple[str, ...]] = set()
        self.fail: set[str] = set()
        self.open: list[dict[str, Any]] = []
        # The rows of each session, by its scope, that the copy's census counts, and of
        # each other scope.
        self.sessions: dict[str, int] = {}
        self.scopes: dict[str, int] = {}
        # The emails the copy's directory ties to each user as verified, each user it was
        # read for, and the contact keys each census of a user scope was given; the other
        # spellings it ties to each user, and the spellings each such census was given.
        self.verified: dict[str, list[str]] = {}
        self.directory_reads: list[str] = []
        self.census_keys: list[list[str]] = []
        self.tied: dict[str, list[str]] = {}
        self.census_spellings: list[list[str]] = []
        # The addresses the copy's claim check counts as an account's, and those at which it
        # holds another person's email alias.
        self.counted: set[str] = set()
        # The addresses of each user's own verified aliases.
        self.own_aliases: dict[str, list[str]] = {}
        self.aliased: list[str] = []
        # The history rows `keep_history_row` was asked for, each with the ops issued before.
        self.history: list[tuple[Any, ...]] = []
        # What the copy holds of a version it lacks, by key: whether any row its key and
        # text select, and the keys of the shared copies of the text; and each call that
        # read it (`scrub_absent_version`), with its flags.
        self.texts: dict[tuple[str, ...], tuple[bool, set[str]]] = {}
        self.absent: list[tuple[Any, ...]] = []
        # The history tombstones `keep_history_tombstone` was asked for: of a delete of a
        # key the copy holds no row of, with its version, type and trace. And the history
        # rows `keep_history_redaction` was asked for, of a version it lacks, with its trace.
        self.tombstones: list[tuple[Any, ...]] = []
        self.swept: list[str] = []
        self.redacted: list[tuple[Any, ...]] = []
        # The label each of those rows was asked for with, in their order.
        self.kept_labels: list[Any] = []
        # ... and with who wrote the row each stands for, and its class.
        self.kept_writers: list[tuple[str, str]] = []
        # When each change request the copy holds was asked, by the (agent, user_id,
        # session_id, memory_key) it is on.
        self.requests: dict[tuple[str, ...], list[datetime]] = {}

        def requests_held(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            keys = {tuple(map(str, k)) for k in params["keys"]}
            held = (at for k in keys for at in self.requests.get(k, []))
            return [{"held": 1}] if any(at <= params["through"] for at in held) else []

        ch.on("SELECT 1 AS held FROM loom.memory_change_requests", requests_held)

        def issuer(name: str, answer: Any = None, *, at: int = 0) -> Any:
            """An in-process op that records its `at`th argument (its keywords when it
            takes none) and answers `answer`."""

            async def issue(*args: Any, **kwargs: Any) -> Any:
                if name in self.fail:
                    raise RuntimeError(f"{name} refused: {SECRET}")
                self.issued.append((name, args[at] if args else kwargs))
                return answer(*args, **kwargs) if callable(answer) else answer

            return issue

        async def heads(keys: list[tuple[str, ...]], **_: Any) -> dict[tuple[str, ...], Any]:
            from server.core.naming import is_shadow

            def held(k: tuple[str, ...]) -> Any:
                return (self.shadowed if is_shadow(k[1]) else self.heads).get(k[5])

            return {k: held(k) for k in keys if held(k) is not None}

        def held_fingerprints(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            keys = [tuple(map(str, k)) for k in params["keys"]]
            columns = restore_carry._FINGERPRINT_KEY
            return [dict(zip(columns, k, strict=True)) for k in keys if k in self.held]

        async def no_worker_ran(ch: Any = None) -> int:
            return 0

        def unfinished(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            row = {"status": "in_progress", "failure_reason": "", "scope_value": ""}
            return [{"erasure_id": r["id"], **row, **r} for r in self.open]

        async def find_history_target(org: str, memory_id: str, version: int, **_: Any) -> Any:
            return SimpleNamespace(
                memory_id=memory_id,
                namespace="n",
                redacted_at=None,
                **_KEY,
                memory_type="semantic",  # no typed record
                tags=[],
            )

        async def read_registry(ch: Any = None) -> bool:
            return True

        async def emit(op: str, **kwargs: Any) -> str:
            self.audits.append((op, kwargs))
            return ""

        async def spellings(org: str, subject: str, **_: Any) -> list[str]:
            return [subject, *self.tied.get(subject, []), *self.verified.get(subject, [])]

        async def verified_spellings(org: str, subject: str, **_: Any) -> list[str]:
            self.directory_reads.append(subject)
            return [subject, *self.verified.get(subject, [])]

        async def verified_tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
            return [subject, *self.tied.get(subject, [])], True

        async def holders_of(org: str, names: Any, ch: Any) -> dict[str, set[str]]:
            """One account holds the user id and each spelling tied to it, and no other."""
            ties = [*self.tied.items(), *self.verified.items()]
            held = {s.lower(): {user} for user, tied in ties for s in (user, *tied)}
            return {n: held[n] for n in names if n in held}

        async def verified_pairs(org: str, persons: Any, ch: Any) -> list[tuple[str, str]]:
            return [(p, a) for p in sorted(persons) for a in self.own_aliases.get(p, [])]

        async def admitted(org: str, pairs: Any, ch: Any, **_: Any) -> dict[Any, str]:
            return {pair: pair[0] for pair in pairs}

        async def addresses_of(org: str, names: Any, ch: Any) -> list[str]:
            return sorted(self.counted & set(names))

        async def ensure() -> None:
            return None

        async def census_of(
            org: str,
            kind: str,
            scope: Any,
            *,
            spellings: Any = None,
            contact_keys: Any = None,
            **_: Any,
        ) -> dict[str, int]:
            if kind == "user_id":
                # As `table_residue` refuses a user scope's census without either.
                if spellings is None or contact_keys is None:
                    raise TypeError("a user-scope census needs spellings and contact keys")
                self.census_keys.append(list(contact_keys))
                self.census_spellings.append(list(spellings))
            if kind != "session":
                # A namespace's scope lists its derived shadow beside it (`erased_scope`).
                names = scope if isinstance(scope, list) else [scope]
                return {"loom.memory": sum(self.scopes.get(str(n), 0) for n in names)}
            return {"loom.conversations": self.sessions.get(str(scope), 0)}

        def blacklist_add(input_obj: Any, pattern_id: str) -> None:
            # The author the row is stamped with.
            self.issued.append(("blacklist.author", writer_actor(fallback=input_obj.created_by)))

        async def keep_history_row(key: Any, memory_id: str, version: int, **_: Any) -> None:
            self.history.append((key, memory_id, version, self.names()))

        async def keep_history_tombstone(
            key: Any,
            memory_id: str,
            version: int,
            *,
            memory_type: str,
            expire_reason: str,
            trace: str,
            **_: Any,
        ) -> bool:
            if "keep_history_tombstone" in self.fail:
                raise RuntimeError(f"keep_history_tombstone refused: {SECRET}")
            if not _.get("apply", True):
                return "unkept" not in self.fail
            if "unkept" in self.fail:
                return False
            self.tombstones.append((key, memory_id, version, memory_type, trace))
            self.swept.append(expire_reason)
            self.kept_labels.append(_["label"])
            self.kept_writers.append((_["actor"], _["source_class"]))
            return True

        async def keep_history_redaction(
            key: Any, memory_id: str, version: int, *, trace: str, **_: Any
        ) -> None:
            self.redacted.append((key, memory_id, version, trace))
            self.kept_labels.append(_["label"])
            self.kept_writers.append((_["actor"], _["source_class"]))

        async def scrub_absent(
            key: tuple[str, ...], memory_id: str, sha: str, **flags: Any
        ) -> tuple[bool, set[str]]:
            self.absent.append((key, memory_id, sha, flags))
            # It takes every shared copy the record names that it is given, when it scrubs
            # the shared copies.
            if flags["shared"]:
                flags["shared_used"].update(c[:2] for c in flags["shared_carried"])
            found, keys = self.texts.get(key, (False, set()))
            if flags["apply"]:
                self.texts[key] = (False, keys)
            return found, keys

        erased = SimpleNamespace(status="completed", residue_count=0, failure_reason="")
        monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
        monkeypatch.setattr(memory_repo, "keep_history_row", keep_history_row)
        monkeypatch.setattr(memory_repo, "keep_history_tombstone", keep_history_tombstone)
        monkeypatch.setattr(memory_repo, "keep_history_redaction", keep_history_redaction)
        monkeypatch.setattr(handlers, "carry_tombstone", issuer("memory.delete", 99))
        ch.on("(scope_kind, scope_value, agent, user_id, session_id, kind", held_fingerprints)
        monkeypatch.setattr(refusals, "insert_clickhouse", issuer("refusals", at=1))
        monkeypatch.setattr(blacklist, "add", issuer("blacklist.add", blacklist_add))
        monkeypatch.setattr(saga, "run_saga", issuer("erasure", erased))
        monkeypatch.setattr(census, "table_residue", census_of)
        monkeypatch.setattr(aliases, "spellings", spellings)
        monkeypatch.setattr(aliases, "verified_spellings", verified_spellings)
        monkeypatch.setattr(aliases, "verified_tie", verified_tie)
        monkeypatch.setattr(alias_rows, "holders_of", holders_of)
        monkeypatch.setattr(alias_rows, "verified_pairs", verified_pairs)
        monkeypatch.setattr(alias_rows, "admitted", admitted)
        monkeypatch.setattr(alias_rows, "addresses_of", addresses_of)
        ch.on("FROM loom.person_aliases", lambda *_: [{"address": a} for a in self.aliased])
        monkeypatch.setattr(entity_key, "ensure", ensure)
        monkeypatch.setattr(memory_repo, "find_history_target", find_history_target)
        scrubbed = SimpleNamespace(redacted=True, refused_head=False, redacted_at=None)
        redact = issuer("redaction", (scrubbed, ()))
        monkeypatch.setattr(curation, "redact_version_with_copies", redact)
        monkeypatch.setattr(curation, "scrub_absent_version", scrub_absent)
        monkeypatch.setattr(grants, "revoke_stored_grant", issuer("grants.revoke", True))
        monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)

        def will_run(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"hit": 1} for r in self.open if r["id"] == params["id"]]

        ch.on("AND (status IN ('queued', 'in_progress')", will_run)
        ch.on("status != 'completed'", unfinished)
        monkeypatch.setattr(repo_registry, "read_registry", read_registry)
        monkeypatch.setattr(audit, "emit", emit)
        monkeypatch.setattr(audit, "emit_strict", emit)

    def names(self) -> list[str]:
        return [name for name, _ in self.issued if name != "blacklist.author"]


def _versions(redacted_at: datetime | None) -> Any:
    """The copy's rows of the versions a read asks for, each with `redacted_at`."""
    return lambda sql, params: [
        {"mid": m, "version": v, "redacted_at": redacted_at, "kept": 0} for m, v in params["pairs"]
    ]


def _grants(
    granted_at: datetime, revoked_at: datetime | None = None, expires_at: datetime | None = None
) -> Any:
    """The copy's grant heads of the (org, namespace, subject) a read asks for."""
    ends = {"granted_at": granted_at, "revoked_at": revoked_at, "expires_at": expires_at}
    return lambda sql, params: [
        {"org": o, "namespace": n, "subject": s} | ends for o, n, s in params["keys"]
    ]


def _copy(ch: RecordingCH | None = None) -> RecordingCH:
    """A restored copy of the same deployment that holds none of the record's entries."""
    ch = _authority(ch or RecordingCH())
    ch.on("FROM loom.blacklist WHERE pattern_id", [])
    ch.on("FROM loom.erasure_requests WHERE id = {id:UUID}", [])
    ch.on("max(last_checkpoint_at)", [])
    ch.on("FROM loom.audit_log", [])
    ch.on("FROM loom.memory FINAL", [])
    # The search rows, chunks, records and runs of the keys it holds no row of
    # (`_derived_held`).
    ch.on("AS lowest FROM loom.memory_embeddings", [])
    ch.on("parent_memory_key AS memory_key", [])
    ch.on("AS lowest FROM loom.memory_records", [])
    ch.on("FROM loom.procedure_runs", [])
    ch.on("AND (memory_id, version) IN", _versions(None))
    ch.on("memory_type = 'profile'", [])  # the profile versions built from a memory
    ch.on(
        "FROM loom.namespace_grants FINAL",
        _grants((BEFORE - timedelta(days=1)).replace(tzinfo=None)),
    )
    return ch


def _head(
    version: int,
    *,
    tombstoned: bool = False,
    lock_mode: str = "",
    source_trace: str = "",
    expire_reason: str = "",
) -> Any:
    return SimpleNamespace(
        memory_id="m-k1",
        version=version,
        tombstoned_at=NOW if tombstoned else None,
        lock_mode=lock_mode,
        lock_until=None,
        source_trace=source_trace,
        expire_reason=expire_reason,
    )


def _run(
    path: Path,
    *,
    apply: bool,
    ch: RecordingCH,
    point: datetime = POINT,
    backup_end: datetime | None = None,
) -> int:
    """The apply of `path` at `point`, the backup ending at `backup_end`, else at `point`."""
    end = point if backup_end is None else backup_end
    return asyncio.run(restore_carry.apply_record(path, point, apply=apply, ch=ch, backup_end=end))


def test_every_kind_is_issued_in_order_with_its_audit_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    path = _record(
        tmp_path,
        _refusal(AFTER),
        _delete(AFTER, "k1"),
        _redaction(AFTER),
        _pattern(AFTER),
        _erasure(AFTER),
        _revoke(AFTER),
    )
    with pipeline_actor(cli_actor("restore-carry")):
        assert _run(path, apply=True, ch=copy.ch) == 0
    # Erasures first, then tombstones, refusals, patterns and revocations.
    assert copy.names() == [
        "erasure",
        "memory.delete",
        "redaction",
        "refusals",
        "blacklist.add",
        "grants.revoke",
    ]
    out = capsys.readouterr().out
    assert out.count(": issued") == 6
    # The refusal rows keep the removal's own actor, class and time.
    rows = copy.issued[3][1]
    assert {r["actor"] for r in rows} == {"human:alice"}
    assert {r["created_at"] for r in rows} == {AFTER.replace(tzinfo=None)}
    # An issued op leaves the audit row its transport would, marked as carried.
    assert [op for op, _ in copy.audits] == [
        "erasure.request",
        "memory.delete",
        "memory.redact",
        "blacklist.add",
        "grants.revoke",
    ]
    assert all(a["subject"]["restore_carry"] is True for _, a in copy.audits)
    assert {a["actor"] for _, a in copy.audits} == {"process:cli:restore-carry"}


def test_an_earlier_entry_is_checked_against_the_copy_and_shown_only_when_issued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A write lands a while after it draws its time (a delete waits for its fences, a
    redaction for its mutations), so every entry but an erasure is read against the copy
    whatever its time; an earlier one the copy holds is counted, not listed."""
    held = [{"erasure_id": _erasure(BEFORE)["id"]}]
    copy = _Copy(
        monkeypatch, _copy(RecordingCH().on("IN {ids:Array(UUID)} AND status = 'completed'", held))
    )
    copy.heads = {"k0": _head(12), "k2": _head(1)}
    copy.held = {
        ("identity", "n", "a", "u1", "-", k, str(u), d)
        for k, u, d in _refusal(BEFORE)["fingerprints"]
    }
    old = BEFORE - timedelta(days=30)
    path = _record(tmp_path, _delete(old, "k0"), _delete(old, "k2"), _refusal(old), _erasure(old))
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((name, head),) = copy.issued
    assert name == "memory.delete" and head is copy.heads["k2"]
    out = capsys.readouterr().out
    assert "m-k2 v10" in out and "m-k0" not in out and " refusal " not in out
    assert "in the copy: 1\n" in out and "earlier entries the copy holds: 2\n" in out


def test_an_erasure_within_the_write_bound_before_the_point_runs_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An erasure stamps its completion before its ledger row lands, on a clock that may
    lag the backup's: one stamped within the bound and the clocks' skew before the point
    is checked against the copy, an earlier one is in it. The copy's checkpoint shows the
    steps no census counts done, so the first runs again past them."""
    first, second = "00000000-0000-0000-0000-0000000000e1", "00000000-0000-0000-0000-0000000000e2"
    completed = RecordingCH().on(
        "IN {ids:Array(UUID)} AND status = 'completed'", [{"erasure_id": second}]
    )
    trusted = [_ledger("in_progress", _ch_user_steps())]
    completed.on("AND (last_checkpoint_at < {before:DateTime}", trusted)
    copy = _Copy(monkeypatch, _copy(completed))
    bound = restore_carry.margin()
    assert bound == timedelta(seconds=8 * 60)  # the default write limit
    late = POINT - bound - timedelta(seconds=CLOCK_MARGIN_S - 1)
    early = POINT - bound - timedelta(seconds=CLOCK_MARGIN_S + 1)
    path = _record(tmp_path, _erasure(late, first), _erasure(early, second))
    assert _run(path, apply=True, ch=copy.ch, point=POINT + timedelta(milliseconds=700)) == 0
    ((_, kwargs),) = copy.issued
    assert kwargs["erasure_id"] == first


def test_a_dry_run_issues_nothing_and_ends_with_the_apply_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    path = _record(
        tmp_path,
        _delete(AFTER),
        _refusal(AFTER),
        _pattern(AFTER),
        _erasure(AFTER),
        _revoke(AFTER),
    )

    def connected(run: Any, *, org_free: Any) -> int:
        assert org_free.kind == "read"
        return asyncio.run(run(copy.ch))

    monkeypatch.setattr(restore_carry, "run_connected", connected)
    times = ["--point", _iso(POINT), "--backup-end", _iso(POINT)]
    rc = app.main(["restore-carry", "apply", "--file", str(path), *times])
    assert rc == 0
    assert copy.issued == [] and copy.audits == []
    captured = capsys.readouterr()
    assert captured.out.count(": would issue") == 5
    assert captured.err.strip().endswith(APPLY_HINT)


def test_a_failed_entry_is_counted_and_the_rest_still_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.fail = {"blacklist.add"}
    path = _record(tmp_path, _pattern(AFTER), _revoke(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 1
    assert copy.names() == ["grants.revoke"]
    captured = capsys.readouterr()
    assert ": failed: RuntimeError" in captured.out and "1 entries failed" in captured.err
    # A pattern is named by its id only, in every line and error.
    assert "00000000-0000-0000-0000-0000000000b1" in captured.out
    assert SECRET not in captured.out + captured.err


def test_a_carried_pattern_keeps_its_id_and_author(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copy = _Copy(monkeypatch, _copy())
    # The CLI's actor, which the command runs under, outranks a body's author.
    with pipeline_actor(cli_actor("restore-carry")):
        assert _run(_record(tmp_path, _pattern(AFTER)), apply=True, ch=copy.ch) == 0
    (_, added), (_, author) = copy.issued
    assert author == "human:bob"
    assert added.pattern == SECRET and added.sweep is False
    subject = copy.audits[0][1]["subject"]
    assert SECRET not in json.dumps(subject) and subject["restore_carry"] is True


@pytest.mark.parametrize(
    ("head", "status"),
    [
        (None, "skipped: the copy does not hold the key"),
        (_head(3, tombstoned=True), "skipped: deleted in the copy"),
        (_head(11), "skipped: the copy holds a later version"),
        (_head(10), "skipped: the copy holds a later version"),
        (_head(3, lock_mode="no_delete"), "issued over the copy's lock"),
        (_head(3), "issued"),
    ],
)
def test_a_carried_delete_tombstones_only_an_older_live_head(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: Any,
    status: str,
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": head}
    rc = _run(_record(tmp_path, _delete(AFTER, "k1", version=10)), apply=True, ch=copy.ch)
    assert rc == 0
    assert f"v10 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    if status.startswith("issued"):
        ((_, tombstoned),) = copy.issued
        assert tombstoned is head
        # Its history row first, which the backup may lack: a redaction reaches it there.
        assert copy.history == [(("o", "n", "a", "u1", "-", "k1"), "m-k1", 3, [])]
    else:
        assert copy.issued == copy.history == []


_RETIRED = "issued, " + restore_carry._DERIVED_ROWS
_NO_KEY = "skipped: the copy does not hold the key"
_DELETED = "skipped: deleted in the copy"


@pytest.mark.parametrize(("copied", "bound"), [(15, 15), (25, 20)])
def test_a_delete_under_a_later_head_retires_below_its_tombstone_and_the_head(
    copied: int, bound: int
) -> None:
    """A memory.delete_version of v10 tombstoned at v20 removed no write after its check:
    one that landed between them is put back above the tombstone. A copy whose head is that
    write keeps its rows, which lie below the tombstone and not below the head."""
    entry = {
        "org": "acme",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": "k1",
        "version": 20,
        "checked": 10,
        "at": NOW.isoformat(),
        "memory_type": "semantic",
    }
    head = SimpleNamespace(tombstoned_at=None, version=copied)
    held = restore_carry._bound(SimpleNamespace(newest={}, deleted={}, apart=set()), entry, head)
    assert held is not None and (held.version, held.checked) == (bound, True)


def test_a_carry_under_a_later_head_keeps_its_tombstone_below_it_or_says_it_cannot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A memory.delete_version of v10 tombstoned at v20, in a copy whose head is v15, a
    write it never removed: its tombstone is kept below the head, above v10, with the
    trace that names v20 and v10, so an export of the copy carries it to another restore.
    When no version there is free, the apply retires the rows all the same, says the
    tombstone is not kept, and exits 3, in the dry run too."""
    from server.memory.app import handlers

    async def retire(*args: Any, **kwargs: Any) -> int:
        return 1

    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    lowest = [key | {"lowest": 3}]
    ch = _copy(RecordingCH().on("AS lowest FROM loom.memory_embeddings", lowest))
    copy = _Copy(monkeypatch, ch)
    copy.heads = {"k1": _head(15)}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    path = _record(tmp_path, _delete(AFTER, "k1", version=20) | {"checked": 10})
    for unkept in (False, True):
        if unkept:
            copy.fail.add("unkept")
        for apply in (False, True):
            copy.tombstones.clear()
            assert _run(path, apply=apply, ch=copy.ch) == (3 if unkept else 0)
            out, err = capsys.readouterr()
            assert restore_carry._REMOVED_ROWS in out
            assert (restore_carry._UNKEPT in out) is unkept
            assert ("deletes are carried without their tombstone" in err) is unkept
            kept = apply and not unkept
            assert [(v, trace.rpartition("@")[2]) for *_, v, _, trace in copy.tombstones] == (
                [(20, f"20:10/0/semantic:20:{DELETED_AT}/10:")] if kept else []
            )
    # A run again after the rows went still says so, and writes no tombstone.
    lowest.clear()
    assert _run(path, apply=True, ch=copy.ch) == 3
    out, err = capsys.readouterr()
    assert f"skipped: the copy holds a later version; {restore_carry._UNKEPT}" in out
    assert "deletes are carried without their tombstone" in err and copy.tombstones == []
    # A later delete the record proves removes the head, whose tombstone names it: nothing
    # is left unkept.
    later = _delete(AFTER + timedelta(seconds=5), "k1", version=30)
    assert (
        _run(
            _record(tmp_path, _delete(AFTER, "k1", version=20) | {"checked": 10}, later),
            apply=True,
            ch=copy.ch,
        )
        == 0
    )
    out, err = capsys.readouterr()
    assert restore_carry._UNKEPT not in out and "without their tombstone" not in err


def test_a_kept_head_whose_redaction_holds_nothing_beside_it_keeps_no_record() -> None:
    """A head an earlier apply kept, under a placeholder hash with no served value, holds
    nothing `carried` reads records for: its entry names none, as `_redaction` reads."""
    row = {
        "redacted_at": NOW,
        "sha": "0",
        "head_quotes": "",
        "head_terms": "",
        "head_served": "",
        "memory_id": "m-k1",
    }
    entry = restore_carry._kept_head_entry("acme", row)
    assert (entry["head_keeps"], entry["head_value"], entry["head_records"]) == (0, "", [])


@pytest.mark.parametrize("checked", [None, 9])
@pytest.mark.parametrize("tombstoned", [False, True])
@pytest.mark.parametrize(
    ("vectors", "chunks", "memory_type", "held", "retired"),
    [
        ([], [], "semantic", None, False),
        ([{"lowest": 12}], [], "semantic", None, False),  # a later write's
        ([], [{"user_id": "u2"}], "semantic", None, False),  # another user's
        ([{"lowest": 3}], [], "semantic", False, False),
        ([{"lowest": 3}], [], "semantic", True, True),
        ([], [{"user_id": "-"}], "semantic", True, True),
        ([], [], "decision", True, True),
        ([], [], "procedural", True, True),
    ],
)
def test_a_delete_of_a_key_the_copy_holds_no_live_row_of_retires_what_was_derived_from_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    vectors: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    memory_type: str,
    held: bool | None,
    retired: bool,
    tombstoned: bool,
    checked: int | None,
) -> None:
    """The copy holds no row of k1, which the store deleted at version 10, or only the
    store's tombstone of it, which a backup that copied the derived tables before the
    delete and loom.memory after holds. When the batch's read finds a live search row of
    the key below that tombstone, a live memory.set chunk of its user or of none, or the
    key is a kind's or a procedure's, whose records or runs `retire_headless` reads
    itself, the apply retires them below the tombstone (`held` None: it is not asked), and
    says so when it held any; the key's older delete finds that done, in the dry run as in
    the apply."""
    from server.memory.app import handlers

    asked: list[tuple[Any, ...]] = []

    async def retire(
        key: Any, kinds: Any, *, version: int, before: Any, checked: bool, apply: bool, **_: Any
    ) -> bool:
        assert before == AFTER.replace(tzinfo=None, microsecond=0)
        asked.append((key, kinds, version, checked, apply))
        return bool(held)

    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    first_run = {"namespace": "n", "memory_key": "k1", "first": _iso(AFTER - timedelta(hours=1))}
    made = {"first": _iso(AFTER - timedelta(hours=1))}  # the chunks' oldest, before the delete
    ch = _copy(
        RecordingCH()
        .on("AS lowest FROM loom.memory_embeddings", [key | v for v in vectors])
        .on("parent_memory_key AS memory_key", [key | made | c for c in chunks])
        .on("AS lowest FROM loom.memory_records", [key | {"lowest": 3}])
        .on("FROM loom.procedure_runs", [first_run])
    )
    copy = _Copy(monkeypatch, ch)
    copy.heads = {"k1": _head(10, tombstoned=True) if tombstoned else None}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    # A memory.delete_version as the newest delete keeps every live head's chunks.
    newest = _delete(AFTER, "k1", version=10) | {"memory_type": memory_type, "checked": checked}
    path = _record(tmp_path, newest | {"version": 8, "checked": None}, newest)
    rows = restore_carry._DELETED_ROWS if tombstoned else restore_carry._DERIVED_ROWS
    left = _DELETED if tombstoned else _NO_KEY
    for apply in (False, True):
        assert _run(path, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        status = f"{'issued' if apply else 'would issue'}, {rows}" if retired else left
        assert f"v8 at {_iso(AFTER)}: {status}\n" in out, out
        assert f"v10 at {_iso(AFTER)}: {left}\n" in out, out
    identity = ("o", "n", "a", "u1", "-", "k1")
    versioned = checked is not None
    types = {memory_type: Removed(10, AFTER.replace(tzinfo=None, microsecond=0))}
    calls = [(identity, types, 10, versioned, a) for a in (False, True)]
    assert asked == ([] if held is None else calls)
    assert copy.issued == [] and copy.audits == []
    # Over no row or the store's tombstone, before the read of what may be held derived
    # from the value retires it, the apply keeps the newest delete's tombstone in the
    # copy's history, which a record of the copy reads it from.
    carried = "10" if checked is None else f"10:{checked}"
    # The v8 memory.delete took every chunk of the key by its time.
    rule = f"{'' if checked is None else checked}:{DELETED_AT}"
    trace = f"restore-carry:{_iso(NOW)}@{carried}/0/{memory_type}:10:{DELETED_AT}/{rule}"
    kept = [(identity, "m-k1", 10, memory_type, trace)]
    assert copy.tombstones == (kept if held is not None else [])
    assert copy.swept == [""] * len(copy.tombstones)


@pytest.mark.parametrize("swept", ["", "blacklist.sweep:p-1"])
def test_a_failed_history_tombstone_is_written_again_before_the_rows_are_retired(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    swept: str,
) -> None:
    """The copy holds no row of k1 and a search row of its deleted value. The apply keeps
    the delete's tombstone in the copy's history before it retires that row, with a
    sweep's marker for a sweep's: when that write fails, the entry fails and retires
    nothing, and a run again writes it and retires the row."""
    from server.memory.app import handlers

    retired: list[bool] = []

    async def retire(key: Any, kinds: Any, *, apply: bool, **_: Any) -> int:
        retired.append(apply)
        return 1

    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    ch = _copy(RecordingCH().on("AS lowest FROM loom.memory_embeddings", [key | {"lowest": 3}]))
    copy = _Copy(monkeypatch, ch)
    copy.heads = {"k1": None}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    path = _record(tmp_path, _delete(AFTER, "k1", version=10) | {"swept": swept})
    copy.fail.add("keep_history_tombstone")
    assert _run(path, apply=True, ch=copy.ch) == 1
    assert "v10 at " in (out := capsys.readouterr().out) and ": failed: " in out
    assert retired == [] and copy.tombstones == []
    copy.fail.clear()
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert f"v10 at {_iso(AFTER)}: {_RETIRED}\n" in capsys.readouterr().out
    assert retired == [True] and len(copy.tombstones) == 1 and copy.swept == [swept]


def test_a_key_the_copy_holds_no_row_of_retires_what_each_of_its_deletes_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """k1 was a note deleted at version 8, then a procedure deleted at 10, and the copy
    holds no row of it: its first entry retires by both types, each bounded by its own
    delete, below the later tombstone and by the later delete's time, and the second finds
    that done."""
    from server.memory.app import handlers

    asked: list[tuple[Any, ...]] = []

    async def retire(
        key: Any, kinds: Any, *, version: int, before: Any, checked: bool, apply: bool, **_: Any
    ) -> bool:
        asked.append((kinds, version, before))
        return True

    ran = {"namespace": "n", "memory_key": "k1", "first": _iso(AFTER)}
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.procedure_runs", [ran])))
    monkeypatch.setattr(handlers, "retire_headless", retire)
    first = _delete(AFTER, "k1", version=8) | {"memory_type": "semantic"}
    later = AFTER + timedelta(seconds=5)
    second = _delete(later, "k1", version=10) | {"memory_type": "procedural"}
    assert _run(_record(tmp_path, first, second), apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v8 at {_iso(AFTER)}: {_RETIRED}\n" in out
    assert f"v10 at {_iso(later)}: {_NO_KEY}\n" in out
    bound = later.replace(tzinfo=None, microsecond=0)
    types = {"semantic": Removed(8, AFTER.replace(tzinfo=None)), "procedural": Removed(10, bound)}
    assert asked == [(types, 10, bound)]


@pytest.mark.parametrize("head", ["none", "older"])
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("left", [False, True])
def test_an_unproven_delete_after_a_proven_one_of_its_key_counts_what_it_alone_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    left: bool,
    apply: bool,
    head: str,
) -> None:
    """k1 was deleted at version 8, a delete the record proves, written again and deleted
    at 10, which it does not. The copy holds no row of it, or a head older than 8. The
    first entry carries its delete; the second counts the rows within its own bound less
    those within the first's, the rows only its own delete removed, in the dry run as in
    the apply, and when the copy holds any it names its line and the apply exits 3."""
    from server.memory.app import handlers

    asked: list[tuple[Any, ...]] = []

    async def retire(key: Any, kinds: Any, *, version: int, apply: bool, **_: Any) -> int:
        asked.append((version, apply))
        return {8: 1, 10: 2 if left else 1}[version]  # nested: 10's bound holds 8's

    made = {"first": _iso(AFTER - timedelta(hours=1))}
    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    ch = _copy(RecordingCH().on("parent_memory_key AS memory_key", [key | made]))
    copy = _Copy(monkeypatch, ch)
    copy.heads = {"k1": _head(7) if head == "older" else None}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    proven = _delete(AFTER, "k1", version=8)
    unproven = _delete(AFTER + timedelta(seconds=5), "k1", version=10) | {"unproven": True}
    rc = _run(_record(tmp_path, proven, unproven), apply=apply, ch=copy.ch)
    out = capsys.readouterr().out
    assert rc == (restore_carry.UNCARRIED_EXIT if left else 0), out
    carried = ("issued" if apply else "would issue") if head == "older" else None
    if carried is None:
        carried = f"{'issued' if apply else 'would issue'}, {restore_carry._DERIVED_ROWS}"
    assert f"v8 at {_iso(AFTER)}: {carried}\n" in out, out
    later = next(x for x in out.splitlines() if " v10 at " in x)
    assert ("not carried: " in later and "line 3 of the record" in later) is left, later
    first = [] if head == "older" else [(8, apply)]
    assert asked == [*first, (10, False), (8, False)]


def test_the_floor_of_an_unproven_delete_counts_by_the_proven_delete_s_own_chunk_rule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A memory.delete_version the record proves retired only the removed value's chunks,
    and a memory.delete it does not prove every chunk of the user's key: what the proven
    carry retires is counted by its own rule, so the rows only the unproven delete removed
    are the difference, and the apply exits 3 naming its line."""
    from server.memory.app import handlers

    asked: list[tuple[int, bool]] = []

    async def retire(key: Any, kinds: Any, *, version: int, checked: bool, **_: Any) -> int:
        asked.append((version, checked))
        return 1 if checked else 2  # a delete_version's bound keeps a live head's chunk

    made = {"first": _iso(AFTER - timedelta(hours=1))}
    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    ch = _copy(RecordingCH().on("parent_memory_key AS memory_key", [key | made]))
    copy = _Copy(monkeypatch, ch)
    copy.heads = {"k1": None}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    proven = _delete(AFTER, "k1", version=8) | {"checked": 7}
    unproven = _delete(AFTER + timedelta(seconds=5), "k1", version=10) | {"unproven": True}
    rc = _run(_record(tmp_path, proven, unproven), apply=False, ch=copy.ch)
    out = capsys.readouterr().out
    assert rc == restore_carry.UNCARRIED_EXIT, out
    assert asked == [(8, True), (10, False), (8, True)]
    later = next(x for x in out.splitlines() if " v10 at " in x)
    assert "not carried: " in later and "line 3 of the record" in later


@pytest.mark.parametrize("head", ["none", "older"])
def test_a_proven_later_delete_of_another_type_leaves_an_unproven_procedure_s_runs_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], head: str
) -> None:
    """k1 was a procedure with a run, deleted at version 8, a delete the record does not
    prove; then a note written and deleted at 10, which it proves and which removed no
    procedure. The copy holds no row of k1, or the procedure's older head, and the run:
    the later delete does not carry the earlier one's runs, so the unproven entry counts
    them, names its line, and the apply exits 3."""
    from server.memory.app import handlers

    asked: list[tuple[int, tuple[str, ...]]] = []

    async def retire(key: Any, kinds: Any, *, version: int, **_: Any) -> int:
        asked.append((version, tuple(sorted(kinds))))
        return 1 + ("procedural" in kinds)  # a search row, and the run by a procedure's

    ran = {"namespace": "n", "memory_key": "k1", "first": _iso(AFTER - timedelta(hours=1))}
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.procedure_runs", [ran])))
    copy.heads = {"k1": _head(7) if head == "older" else None}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    unproven = _delete(AFTER, "k1", version=8) | {"memory_type": "procedural", "unproven": True}
    proven = _delete(AFTER + timedelta(seconds=5), "k1", version=10)
    rc = _run(_record(tmp_path, unproven, proven), apply=True, ch=copy.ch)
    out = capsys.readouterr().out
    assert rc == restore_carry.UNCARRIED_EXIT, out
    first = next(x for x in out.splitlines() if " v8 at " in x)
    assert "not carried: " in first and "line 2 of the record" in first, first
    # The floor at the narrower bound: v8, of no type the proven delete removed.
    assert (8, ("procedural",)) in asked and (8, ()) in asked


def test_the_floor_counts_only_what_both_bounds_reach_under_a_later_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """k1 was a procedure with a run, deleted at v8, which the record does not prove, then a
    note deleted at v12, which it proves. The copy's live head is the note at v9, whose
    own search row the proven bound reaches and the unproven one, capped at the head, does
    not: the rows both reach are counted at the narrower bound, so the run only the
    unproven delete removed stays counted, named, and the apply exits 3."""
    from server.memory.app import handlers

    ran_at = AFTER - timedelta(hours=1)

    async def retire(key: Any, kinds: Any, *, version: int, before: Any, **_: Any) -> int:
        search = 9 < version  # the copy's later head's own search row
        run = "procedural" in kinds and ran_at.replace(tzinfo=None) <= kinds["procedural"].at
        return int(search) + int(run)

    ran = {"namespace": "n", "memory_key": "k1", "first": _iso(ran_at)}
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.procedure_runs", [ran])))
    copy.heads = {"k1": _head(9)}
    monkeypatch.setattr(handlers, "retire_headless", retire)
    unproven = _delete(AFTER, "k1", version=8) | {"memory_type": "procedural", "unproven": True}
    proven = _delete(AFTER + timedelta(seconds=5), "k1", version=12)
    rc = _run(_record(tmp_path, unproven, proven), apply=False, ch=copy.ch)
    out = capsys.readouterr().out
    assert rc == restore_carry.UNCARRIED_EXIT, out
    first = next(x for x in out.splitlines() if " v8 at " in x)
    assert "not carried: " in first and "beside the copy's later head" in first, first


def test_held_rows_are_skipped_and_a_partly_held_refusal_writes_the_rest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The erasure completed within the margin before the point, by the copy's own row.
    completed = POINT - timedelta(seconds=CLOCK_MARGIN_S + 1)
    held_run = _ledger("completed", []) | {"completed_at": completed.replace(tzinfo=None)}
    ch = RecordingCH()
    ch.on("FROM loom.blacklist WHERE pattern_id", [{"pid": _pattern(AFTER)["pattern_id"]}])
    ch.on("AND (last_checkpoint_at < {before:DateTime}", [held_run])
    ch.on("FROM loom.namespace_grants FINAL", _grants(NOW, NOW))
    copy = _Copy(monkeypatch, _copy(ch))
    copy.held = {("identity", "n", "a", "u1", "-", "value", "0", "a" * 64)}
    erasure = _erasure(completed)
    path = _record(tmp_path, _refusal(AFTER), _pattern(AFTER), erasure, _revoke(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((name, rows),) = copy.issued
    assert name == "refusals" and [r["kind"] for r in rows] == ["literal"]
    out = capsys.readouterr().out
    assert "skipped: the copy holds it" in out
    assert "skipped: completed in the copy" in out
    assert "skipped: no live grant in the copy" in out


def _ledger(status: str, steps: list[str], residue: str = "") -> dict[str, Any]:
    """The copy's latest trusted ledger row of an erasure, as `trusted_row` reads it."""
    return {
        "status": status,
        "completed_at": None,
        "failure_reason": "",
        "steps_completed": steps,
        "residue": residue,
        "saga_scope": "user_id",
        "mirror_marked": 0,
    }


def test_an_erasure_runs_again_under_its_own_id_and_request_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _Copy(monkeypatch, _copy())
    entry = _erasure(AFTER)
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    ((name, kwargs),) = copy.issued
    assert name == "erasure" and kwargs["erasure_id"] == entry["id"]
    requested = (AFTER - timedelta(seconds=30)).replace(tzinfo=None)
    assert kwargs["requested_at"] == requested
    # The stores the restore did not bring back keep what the user sent after the erasure.
    assert kwargs["previously_completed"] == restore_carry._not_restored()
    assert {"langfuse.delete_user", "authority_copy.forget"} <= kwargs["previously_completed"]
    # Nor is a source's owner told again: the store's run told them.
    told = {"source_owner.capture", "source_owner.notify"}
    assert told <= kwargs["previously_completed"]
    row = kwargs["row"]
    # Its rows name the record: a later apply of another record trusts them by time alone.
    assert row["attempts"] == 1 and row["actor"] == f"process:cli:restore-carry/{_iso(NOW)}"
    assert row["requested_at"] == requested and row["purge"] is True
    assert f"{entry['id']} (o user_id) at {_iso(AFTER)}: issued, residue 0" in (
        capsys.readouterr().out
    )


def test_an_erasure_s_record_is_written_before_its_run_and_one_refused_fails_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backup from before the request holds no governance record of it, and its saga's
    steps write under that record (`journalled_by`): the apply writes it again, under the
    erasure's id, before the run's first write, as `loom reconcile` does. A refused one
    fails the entry before any write, a session's that runs no step too; the dry run writes
    none."""
    from server.core import governance_journal
    from server.core.errors import GovernanceOutboxUnavailable
    from server.erasure.app import saga
    from server.erasure.app.saga_steps import SESSION_STEPS, authority_steps

    session = [n for n, _ in authority_steps(SESSION_STEPS)]
    ledger = _ledger("in_progress", session) | {"saga_scope": "session"}
    trusted = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [ledger])
    copy = _Copy(monkeypatch, _copy(trusted))
    recorded: list[tuple[Any, list[str]]] = []

    async def record(change: Any, **_: Any) -> list[str]:
        if "record" in copy.fail:
            raise GovernanceOutboxUnavailable()
        recorded.append((change.body["erasure_id"], copy.names()))
        return [change.record_id]

    async def carried(*args: Any) -> None:
        copy.issued.append(("session.carried", args[2]))

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(saga, "complete_session_carried", carried)
    census = {"verified_at": _iso(POINT - timedelta(minutes=2))}
    for entry, issued in (
        (_erasure(AFTER), "erasure"),
        (_erasure(AFTER) | _SESSION | census, "session.carried"),
    ):
        path = _record(tmp_path, entry)
        copy.fail.discard("record")
        copy.issued.clear()
        recorded.clear()
        assert _run(path, apply=False, ch=copy.ch) == 0
        assert recorded == []
        assert _run(path, apply=True, ch=copy.ch) == 0
        assert recorded == [(entry["id"], [])] and copy.names() == [issued]
        copy.issued.clear()
        copy.audits.clear()
        copy.fail.add("record")
        assert _run(path, apply=True, ch=copy.ch) == 1
        assert copy.issued == [] and copy.audits == []
        assert ": failed: " in capsys.readouterr().out


def test_a_carried_delete_writes_its_op_s_record_first_and_one_refused_fails_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A carry writes under its op's governed path, as the op did, with no record the
    backup holds: a memory.delete's names the memory id, a memory.delete_version's the
    version it checked too, each filed under the entry's identity, and goes before the
    tombstone. A refused one fails the entry with nothing written; the dry run writes none."""
    from server.core import governance_journal
    from server.core.errors import GovernanceOutboxUnavailable

    copy = _Copy(monkeypatch, _copy())
    recorded: list[tuple[str, dict[str, Any], str, list[str]]] = []

    async def record(changes: Any, **_: Any) -> list[str]:
        if "record" in copy.fail:
            raise GovernanceOutboxUnavailable()
        for c in changes:
            recorded.append((c.kind, dict(c.body), c.agent, copy.names()))
        return [c.record_id for c in changes]

    monkeypatch.setattr(governance_journal, "record", record)
    for entry, kind, body in (
        (_delete(AFTER), "memory.delete", {"ids": ["m-k1"]}),
        (_delete(AFTER) | {"checked": 1}, "memory.delete_version", {"ids": ["m-k1"], "version": 1}),
    ):
        copy.heads = {"k1": _head(1)}
        copy.issued.clear()
        copy.fail.discard("record")
        recorded.clear()
        path = _record(tmp_path, entry)
        assert _run(path, apply=False, ch=copy.ch) == 0
        assert recorded == []
        assert _run(path, apply=True, ch=copy.ch) == 0
        assert recorded == [(kind, body, "a", [])] and copy.names() == ["memory.delete"]
        copy.issued.clear()
        copy.history.clear()
        copy.fail.add("record")
        assert _run(path, apply=True, ch=copy.ch) == 1
        assert copy.issued == [] and copy.history == []
        assert ": failed: " in capsys.readouterr().out


def test_an_erasure_trusts_only_the_copys_checkpoints_from_before_the_point(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A table the backup copied before the ledger may lack the deletes of a step the
    ledger shows done after the point: only rows checkpointed before it, or written by an
    earlier apply, are read; a step whose tables the last census found rows in runs."""
    ledger = _ledger(
        "in_progress", ["memory.tombstone", "memory_chunks.tombstone"], '{"memory_chunks": 2}'
    )
    copy = _Copy(
        monkeypatch,
        _copy(RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [ledger])),
    )
    path = _record(tmp_path, _erasure(AFTER))
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert "would issue (1 steps done in the copy)" in capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((_, kwargs),) = copy.issued
    assert kwargs["previously_completed"] == {"memory.tombstone"} | restore_carry._not_restored()
    (read, *_) = copy.ch.statements("AND (last_checkpoint_at < {before:DateTime}")
    # A step's checkpoint is stamped on its process's clock, which may lag the backup's by
    # the clocks' skew: one that landed in the backup can read up to that much before it.
    assert read.params["before"] == POINT - timedelta(seconds=CLOCK_MARGIN_S)
    assert read.params["actor"] == f"process:cli:restore-carry/{_iso(NOW)}"


def test_a_later_run_of_an_erasure_the_copy_holds_completed_is_not_carried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every saga but a session's fences its scope's writes while it runs, not once it
    completed, and the recovery worker can run one again that it listed failed before a
    resume completed it: that run runs again the steps the listed row lacked. The copy
    holds the first run's completed row, two minutes before the point; the record names
    the later run's completion six minutes after the point, four after the backup's end.
    The copy shows none of that run's steps, and a step may reach a row no census counts,
    a grant made since: it is not carried, whatever the copy holds, dry run included, and
    no step runs. A completion the copy's own row names, to the second, is skipped, and
    an earlier run's row stamped later, on a clock that ran fast, is not that one."""
    first = POINT - timedelta(minutes=2)
    held_run = _ledger("completed", ["memory.tombstone", "x.y"])
    held_run |= {"completed_at": first.replace(tzinfo=None)}
    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [held_run])
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    end = POINT + timedelta(minutes=2)

    def applied(entry: dict[str, Any], rc: int = 0, apply: bool = True) -> str:
        copy.issued.clear()
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        return capsys.readouterr().out

    later = _erasure(POINT + timedelta(minutes=6))
    for held in (1, 0):
        copy.scopes["u1"] = held
        for apply in (True, False):
            out = applied(later, rc=3, apply=apply)
            assert "not carried: the copy holds the completed row of an earlier run of it" in out
            assert copy.issued == []
    assert ": skipped: completed in the copy\n" in applied(_erasure(first + timedelta(seconds=0.5)))
    assert copy.issued == []
    fast = _erasure(first - timedelta(seconds=2))
    assert "not carried: the copy holds the completed row of an earlier run" in applied(fast, rc=3)


def test_a_completion_stamped_within_the_skew_before_the_point_runs_the_erasure_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A step's checkpoint is stamped on its process's clock: with that clock 3 seconds
    slow, a saga that completed a second into the backup stamps its completed row 2
    seconds before the point, and the backup may hold its ledger row without its deletes.
    That row is not trusted: the saga runs again past the steps of the latest row checkpointed
    more than the skew before the point. With none it is not carried: the copy shows no
    step done of those that change rows no census counts (`_held_since`)."""
    done = _ch_user_steps()
    rows = [
        (POINT - timedelta(minutes=2), _ledger("in_progress", done)),
        (POINT - timedelta(seconds=2), _ledger("completed", [*done, "x.y"])),
    ]

    def trusted(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        before = params["before"].replace(tzinfo=UTC)
        held = [row for at, row in rows if at < before]
        return held[-1:]

    copy = _Copy(
        monkeypatch,
        _copy(RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", trusted)),
    )
    path = _record(tmp_path, _erasure(POINT - timedelta(seconds=2)))
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((_, kwargs),) = copy.issued
    assert kwargs["previously_completed"] == set(done) | restore_carry._not_restored()
    assert ": issued, residue 0\n" in capsys.readouterr().out
    rows.pop(0)
    copy.issued.clear()
    assert _run(path, apply=True, ch=copy.ch) == 3
    assert copy.issued == []
    assert "change rows no census counts" in capsys.readouterr().out


def test_an_erasure_a_later_run_completed_after_the_backup_is_held_by_its_first_completion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The recovery worker can run a saga again that it listed failed after its
    `grants.revoke`, once a resume completed it: that run runs only the steps after it and
    completes six minutes after the point. The copy holds the first completion, 2 seconds
    before the point and within the skew, so untrusted, and a grant made during the
    2-minute backup, which the source kept. The record's first completion is before the
    backup's end: a step left to run changes rows no census counts, so it is not carried,
    dry run included, and no step runs. With no earlier completion it runs."""
    done = _ch_user_steps()
    first = POINT - timedelta(seconds=2)
    held = (first, _ledger("completed", [*done, "x.y"]))

    def trusted(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [row for at, row in (held,) if at < params["before"].replace(tzinfo=UTC)]

    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", trusted)
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    end = POINT + timedelta(minutes=2)
    later = _erasure(POINT + timedelta(minutes=6))
    for apply in (False, True):
        path = _record(tmp_path, later | {"first_at": _iso(first)})
        assert _run(path, apply=apply, ch=copy.ch, backup_end=end) == 3
        assert copy.issued == []
        assert "change rows no census counts" in capsys.readouterr().out
    assert _run(_record(tmp_path, later), apply=True, ch=copy.ch, backup_end=end) == 0
    assert copy.names() == ["erasure"]


def test_an_erasure_completed_before_the_backup_s_end_is_not_run_in_a_copy_of_its_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every saga but a session's fences its scope's writes while it runs, and its scope
    writes again once it completed. In a 4-minute backup that copied the ledger first, an
    erasure that completed 70 seconds in leaves the copy no checkpoint of it, and a value
    its user wrote 3 minutes in, which the store kept: run again, its steps would delete
    it, and no time in every table tells it from the rows the saga deleted. One that
    completed before the backup's end and the clocks' skew is not carried in a copy that
    holds rows of its scope, dry run included, and no step runs. Nor in one that holds
    none while a step left to run changes rows no census counts: a writer grant made
    after it completed, which `grants.revoke` would remove. Once the copy shows each of
    those steps done the others run, and every step runs for one completed later, after
    the backup copied every table."""
    from server.erasure.app import speaker_saga

    trusted: list[dict[str, Any]] = []
    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", trusted)
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    end = POINT + timedelta(minutes=4)

    def applied(entry: dict[str, Any], *, apply: bool = True, rc: int = 0) -> list[str]:
        copy.issued.clear()
        path = _record(tmp_path, entry)
        assert _run(path, apply=apply, ch=copy.ch, backup_end=end) == rc
        return copy.names()

    during = _erasure(POINT + timedelta(seconds=70))
    copy.scopes["u1"] = 1
    for apply in (False, True):
        assert applied(during, apply=apply, rc=3) == []
        out, err = capsys.readouterr()
        assert "not carried: it first completed before the backup's end and the clocks' skew" in out
        assert "the copy holds 1 rows of its scope" in out
        again = "send `erasure.request` again for the scope its line in the record names"
        assert f"no step runs; {again}: that request deletes them all" in out
        assert "1 erasures are not carried" in err
    # Within the skew of the end's second; past it, every table was copied before.
    edge = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S, milliseconds=500))
    assert applied(edge, rc=3) == []
    assert applied(_erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1))) == ["erasure"]
    # A namespace's census counts its scope, and so does a speaker's.
    copy.scopes["n"] = 2
    space = during | {"scope_type": "namespace", "scope_value": "n"}
    assert applied(space, rc=3) == []
    assert "the copy holds 2 rows of its scope" in capsys.readouterr().out

    async def start_run(org: str, erasure_id: str, scope: str, row: Any, **_: Any) -> Any:
        return SimpleNamespace(scope=scope)

    async def speaker_residue(run: Any) -> dict[str, int]:
        return {"turns": 4}

    monkeypatch.setattr(speaker_saga, "start_run", start_run)
    monkeypatch.setattr(speaker_saga, "speaker_residue", speaker_residue)
    identifiers = {"emails": ["a" * 64], "slack_user_ids": [], "speaker_names": []}
    person = {"v": "speaker:v1", "namespaces": ["n"], "identifiers": identifiers}
    speaker_scope = {"scope_type": "speaker", "scope_value": json.dumps(person)}
    speaker = during | speaker_scope
    assert applied(speaker, rc=3) == []
    out = capsys.readouterr().out
    assert "the copy holds 4 rows of its scope" in out
    # Its ledger row holds the stored form, which `erasure.request` refuses.
    assert "no step runs; run `erasure.speaker_preview` for the speaker again" in out
    # A speaker's saga fences no write: one that completed after the end and the skew is
    # not carried either when it was requested before them, and runs when it was not.
    done = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1)) | speaker_scope
    assert applied(done | {"requested_at": _iso(POINT + timedelta(seconds=10))}, rc=3) == []
    assert "a speaker's erasure fences no write, and it was requested before" in (
        capsys.readouterr().out
    )
    late = _iso(end + timedelta(seconds=CLOCK_MARGIN_S + 1))
    assert applied(done | {"requested_at": late}) == ["erasure"]
    # The copy's ledger holds it unfinished: the line says the recovery worker runs it.
    copy.open.append(during)
    assert applied(during, rc=3) == []
    assert "the recovery worker of a server started on the copy may run it again" in (
        capsys.readouterr().out
    )
    copy.open.clear()
    # A copy that holds no row its census counts may still hold a grant made since, which
    # the rerun's `grants.revoke` would remove: not carried, dry run included.
    copy.scopes["u1"] = 0
    for apply in (False, True):
        assert applied(during, apply=apply, rc=3) == []
        out = capsys.readouterr().out
        assert "change rows no census counts" in out and "grants.revoke" in out, out
    # The copy's checkpoint before the point shows every step done but `grants.revoke`:
    # the line names that one, and no step that changes no table.
    trusted.append(_ledger("in_progress", [s for s in _ch_user_steps() if s != "grants.revoke"]))
    assert applied(during, rc=3) == []
    out = capsys.readouterr().out
    assert "the steps it would run, grants.revoke, change rows no census counts" in out, out
    # Once it shows each of those done, the census-counted steps left run.
    uncounted = [s for s in _ch_user_steps() if STEP_ONLY_TABLES.get(s)]
    trusted[0] = _ledger("in_progress", uncounted)
    assert applied(during) == ["erasure"]
    ((_, kwargs),) = copy.issued
    assert set(uncounted) <= kwargs["previously_completed"]
    assert "memory.tombstone" not in kwargs["previously_completed"]


def test_a_user_erasure_runs_and_counts_by_the_person_hashes_its_saga_pinned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A user saga pins the person hashes of the emails the directory tied to the user as
    verified when it first ran, and keys its steps and its census by them. The copy's
    directory may be older: an email verified for the user after the backup ties none
    there. The record's pin, an empty one too, keys the copy's census of the scope and
    the rerun's steps, and the copy's verified emails are read for a record that pins
    none. A line not carried says when the copy's directory ties none of some pinned
    emails to the user: a run in the copy, a request sent again among them, misses those
    emails' records."""
    from server.core import keyed_hash
    from server.erasure.domain.person_hash import person_hash
    from server.erasure.domain.receipts import pinned_person_hashes

    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [])
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    end = POINT + timedelta(minutes=4)
    pinned = ["b" * 64]
    again = "verified emails the copy's directory does not tie to the user (1)"

    def applied(entry: dict[str, Any], *, apply: bool = True, rc: int = 0) -> str:
        copy.issued.clear()
        copy.directory_reads.clear()
        copy.census_keys.clear()
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        return capsys.readouterr().out

    # Completed 70 seconds into the backup: the copy's census of its scope decides.
    during = _erasure(POINT + timedelta(seconds=70))
    for pin, keys in ((pinned, keyed_hash.contact_keys(pinned)), ([], [])):
        for apply in (False, True):
            out = applied(during | {"person_hashes": pin}, apply=apply, rc=3)
            assert copy.census_keys == [keys]
            assert "not carried" in out
            # The copy's directory is read for the line alone, of a pin it ties none of.
            assert (again in out, copy.directory_reads) == ((True, ["u1"]) if pin else (False, []))
    assert again not in applied(during, rc=3)
    assert copy.directory_reads == ["u1"]
    assert copy.census_keys == [[]]
    # The copy's directory ties the pinned email: the line asks nothing more.
    copy.verified["u1"] = ["ana@acme.com"]
    tied = [person_hash("o", "email", "ana@acme.com")]
    both = sorted([*SPELLED, person_hash("o", "form", "ana@acme.com")])
    spelled = {"spelling_hashes": both, "naming_hashes": both}
    out = applied(during | {"person_hashes": tied} | spelled, rc=3)
    assert copy.census_keys == [keyed_hash.contact_keys(tied)]
    assert "not carried" in out and "does not tie" not in out
    # The line compares person hashes, which need no entity key: one not carried for an
    # earlier run's completed row, which no census reads, says it in a process that
    # loaded none.
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    copy.verified["u1"] = []
    assert again in asyncio.run(restore_carry._repinned(during | {"person_hashes": pinned}))
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    # Completed after the backup: the rerun's ledger row pins them for its steps.
    after = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1))
    for pin in (pinned, []):
        applied(after | {"person_hashes": pin})
        ((name, kwargs),) = copy.issued
        assert name == "erasure"
        assert pinned_person_hashes(kwargs["row"]) == pin
    applied(after)
    ((_, kwargs),) = copy.issued
    assert pinned_person_hashes(kwargs["row"]) is None


def test_a_user_erasure_is_not_carried_where_the_copy_ties_no_spelling_its_saga_keyed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A user saga pins the `form` hashes of the user's spellings, and its steps and its
    census read the spellings from the directory. The copy's directory may be older: an
    email tied to the user's handle after the backup is tied to no one there, so a run in
    the copy would leave the rows the saga deleted under it and count none of them. Such
    an entry is not carried, dry run included: no census of the copy and no step runs, and
    its line counts the spellings, names none, and says to tie them again first. One whose
    pinned spellings the copy's directory all ties, in any case, is carried, its rerun's
    row keeping the pin. A line not carried for another reason says how many spellings a
    run in the copy misses.

    The copy's directory may also tie one the store's no longer did when the saga ran, as
    the email of an account released since the backup: a run in the copy would delete the rows
    under it, which the store kept. That entry is not carried either, and its line counts
    the extra spellings. Each such line says to put the copy's directory right, by the
    guide's steps, with every process stopped, and run the apply again, which carries the
    erasure once both tie the same. The run's last line says so too, and not to send
    `erasure.request` for it, which would delete what the store kept."""
    from server.core.paths import REPO_ROOT
    from server.erasure.domain.receipts import pinned_spelling_hashes

    first = (POINT - timedelta(minutes=2)).replace(tzinfo=None)
    trusted: list[dict[str, Any]] = []
    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", trusted)
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    end = POINT + timedelta(minutes=4)
    pinned = sorted(person_hash("o", "form", s) for s in ("u1", "u1@acme.com"))
    untied = "not carried: the copy's directory does not tie to the user 1 of the spellings"
    guide, _, anchor = restore_carry.SPELLINGS_DOC.partition("#")
    titles = [x for x in (REPO_ROOT / guide).read_text().splitlines() if x.startswith("### ")]
    assert anchor in {t.removeprefix("### ").lower().replace(" ", "-") for t in titles}
    ended: list[str] = []

    def spelled(hashes: list[str]) -> dict[str, list[str]]:
        """What a saga pins of a user with no alias: each spelling names them too."""
        return {"spelling_hashes": hashes, "naming_hashes": hashes}

    def applied(entry: dict[str, Any], *, apply: bool = True, rc: int = 0) -> str:
        copy.issued.clear()
        copy.census_spellings.clear()
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        captured = capsys.readouterr()
        ended[:] = [captured.err]
        return captured.out

    def put_right_first(out: str) -> bool:
        """The line and the run's last one send the operator to the guide's steps before
        any request."""
        assert "; once the apply ran with `--apply`, and with every server and " in out, out
        assert "then run the apply again, which checks it again" in out, out
        assert "1 erasures are not carried since the copy's directory ties" in ended[0], ended
        assert "for each one named" not in ended[0], ended
        return restore_carry.SPELLINGS_DOC in out and restore_carry.SPELLINGS_DOC in ended[0]

    # Completed after the backup, and 70 seconds into it, whose census would decide.
    after = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1))
    for entry in (after, _erasure(POINT + timedelta(seconds=70))):
        for apply in (False, True):
            out = applied(entry | spelled(pinned), apply=apply, rc=3)
            assert untied in out and put_right_first(out), out
            assert "u1@acme.com" not in out
            assert (copy.issued, copy.census_spellings) == ([], [])
    # The copy's directory ties the email, in another case: carried, its row keeping the pin.
    copy.tied["u1"] = ["U1@acme.com"]
    applied(after | spelled(pinned))
    ((name, kwargs),) = copy.issued
    assert name == "erasure" and pinned_spelling_hashes(kwargs["row"]) == pinned
    # Only the user id was pinned: the email, untied in the store since, is extra here.
    own, moved = [person_hash("o", "form", "u1")], "u1@other.example"
    extra = "the copy's directory ties to the user spellings the store's did not when its saga ran"
    for entry in (after, _erasure(POINT + timedelta(seconds=70))):
        for apply in (False, True):
            out = applied(entry | spelled(own), apply=apply, rc=3)
            assert f"not carried: {extra} (1, " in out and "untie the extra ones" in out, out
            assert put_right_first(out) and "tie the missing" not in out, out
            assert "acme.com" not in out.lower()
            assert (copy.issued, copy.census_spellings) == ([], [])
    # Untied here as in the store, the apply run again carries it.
    copy.tied.clear()
    assert ": issued, residue 0" in applied(after | spelled(own))
    # Another email in its place: one missing and one extra.
    copy.tied["u1"] = [moved]
    out = applied(after | spelled(pinned), rc=3)
    assert untied in out and extra in out and copy.issued == [], out
    assert "tie the missing ones to the user again and untie the extra ones" in out, out
    copy.tied.clear()
    # Not carried as an earlier run's: the line says what a run in the copy misses.
    trusted.append(_ledger("completed", ["memory.tombstone"]) | {"completed_at": first})
    later = _erasure(POINT + timedelta(minutes=6))
    out = applied(later | spelled(pinned), rc=3)
    assert "not carried: the copy holds the completed row of an earlier run of it" in out
    assert "spellings the copy's directory does not tie to the user (1)" in out, out
    assert "u1@acme.com" not in out
    # ... or deletes besides.
    copy.tied["u1"] = [moved]
    out = applied(later | spelled(own), rc=3)
    assert "not carried: the copy holds the completed row of an earlier run of it" in out
    assert "the store's did not when its saga ran (1), whose rows a run in the copy deletes" in out
    assert "untie the extra ones" in out and moved not in out, out
    assert "for each one named, after what its line says to do first" in ended[0], ended


@pytest.mark.parametrize("tied", [[], ["u1@other.example"]])
def test_a_user_erasure_whose_record_pins_no_spelling_is_not_carried(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    tied: list[str],
) -> None:
    """An older build's saga pinned none of the spellings it found the user's rows under.
    Where the copy's directory ties the user an email, the store's may have tied none; where
    it ties the user id alone, the store's may have tied one: nothing tells, so no step
    runs, dry run included, and the line says to compare the accounts before a request. One
    that pins the spellings and not the addresses is no better. A principal that has one
    spelling runs: the store found it under no other."""
    first = (POINT - timedelta(minutes=2)).replace(tzinfo=None)
    trusted: list[dict[str, Any]] = []
    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", trusted)
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    copy.tied["u1"] = tied
    end = POINT + timedelta(minutes=4)

    def applied(entry: dict[str, Any], *, apply: bool = True, rc: int = 3) -> tuple[str, str]:
        copy.issued.clear()
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        captured = capsys.readouterr()
        return captured.out, captured.err

    unknown = "the record pins none of the spellings its saga found the user's rows under"
    after = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1))
    older = after | dict.fromkeys(restore_carry._SPELLING_PINS)
    for entry in (older, after | {"address_hashes": None}, after | {"naming_hashes": None}):
        for apply in (False, True):
            out, err = applied(entry, apply=apply)
            assert f"not carried: {unknown}" in out and "no step runs" in out, out
            assert restore_carry.SPELLINGS_DOC in out and "other.example" not in out, out
            assert "1 erasures are not carried: send `erasure.request`" in err, err
            assert copy.issued == []
    # One not carried for another reason says it too.
    trusted.append(_ledger("completed", ["memory.tombstone"]) | {"completed_at": first})
    out, _ = applied(older)
    assert "not carried: the copy holds the completed row of an earlier run of it" in out
    assert f"; {unknown}" in out and "before it runs" in out, out
    trusted.clear()
    out, _ = applied(older | {"scope_value": "sa:bot"}, rc=0)
    assert ": issued, residue 0\n" in out and [name for name, _ in copy.issued] == ["erasure"]


def test_a_user_erasure_is_not_carried_where_other_aliases_name_the_user_in_the_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A verified alias is no spelling of its person, and the ledger steps of their
    erasure still take the entries another caller typed it in (`naming_spellings`).
    Verified after the backup, the store's saga found the entries under it and a run in the
    copy would leave them; removed before the saga ran, the store kept them and the run
    would take them. Neither is carried until the copy holds the same alias."""
    from server.erasure.domain.receipts import pinned_naming_hashes

    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [])
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    copy.tied["u1"] = []
    end, alias = POINT + timedelta(minutes=4), "u1@alias.example"
    after = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1))

    def applied(entry: dict[str, Any], rc: int, *, apply: bool = True) -> str:
        copy.issued.clear()
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        return capsys.readouterr().out

    for apply in (False, True):
        out = applied(after | {"naming_hashes": NAMING}, 3, apply=apply)
        assert "does not tie to the user 1 of the spellings" in out and alias not in out, out
        assert copy.issued == []
    copy.own_aliases["u1"] = [alias]
    assert ": issued, residue 0\n" in applied(after | {"naming_hashes": NAMING}, 0)
    ((_, kwargs),) = copy.issued
    assert pinned_naming_hashes(kwargs["row"]) == NAMING
    for apply in (False, True):
        out = applied(after, 3, apply=apply)
        assert "ties to the user spellings the store's did not" in out and alias not in out, out
        assert copy.issued == []


@pytest.mark.parametrize("held_by", ["the store", "the copy"])
def test_a_user_erasure_is_not_carried_where_the_copy_counts_other_addresses_as_the_users(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    held_by: str,
) -> None:
    """The same spellings may hold other addresses of the user: a user id that is an email
    counts as an account's once one holds it, and the alias steps then delete another
    person's alias at it. An account since the backup, the store deleted the alias and a run
    in the copy would leave it; no account's any more when the saga ran, the store kept the
    alias and the run would delete it. Either is not carried, dry run included, until the
    copy counts the same. A copy that holds no alias at such an address has none to leave
    or delete: the erasure runs."""
    from server.erasure.domain.receipts import pinned_address_hashes

    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", trusted := [])
    copy = _Copy(monkeypatch, _copy(ch.on("SELECT mirror, namespace FROM", [])))
    end = POINT + timedelta(minutes=4)
    email = "u1@acme.com"
    store_holds = held_by == "the store"
    entry = _erasure(end + timedelta(seconds=CLOCK_MARGIN_S + 1)) | {
        "scope_value": email,
        "spelling_hashes": ADDRESSED,
        "address_hashes": ADDRESSED if store_holds else [],
        "naming_hashes": ADDRESSED,
    }
    copy.counted = set() if store_holds else {email}
    copy.aliased = [email, "ana@acme.com"]
    says, does = (
        ("does not hold 1 of the user's addresses verified", "verify the addresses only the store")
        if store_holds
        else ("holds addresses of the user verified that the store's did not", "end the verif")
    )

    def applied(apply: bool, rc: int) -> str:
        copy.issued.clear()
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        return capsys.readouterr().out

    for apply in (False, True):
        out = applied(apply, 3)
        assert f"not carried: the copy's directory {says}" in out and does in out, out
        assert restore_carry.SPELLINGS_DOC in out and "acme.com" not in out, out
        assert copy.issued == []
    first = (POINT - timedelta(minutes=2)).replace(tzinfo=None)
    trusted.append(_ledger("completed", ["memory.tombstone"]) | {"completed_at": first})
    out = applied(True, 3)
    assert "the completed row of an earlier run of it" in out and does in out, out
    trusted.clear()
    # No alias of another person at the address: the run changes nothing by it.
    copy.aliased = ["ana@acme.com"]
    assert ": issued, residue 0\n" in applied(True, 0)
    # Put right, the copy counts the same: the run takes the alias, or leaves it.
    copy.aliased, copy.counted = [email], {email} if store_holds else set()
    assert ": issued, residue 0\n" in applied(True, 0)
    ((_, kwargs),) = copy.issued
    assert pinned_address_hashes(kwargs["row"]) == entry["address_hashes"]


@pytest.mark.parametrize("resumed", [True, False])
def test_a_resumed_speaker_erasure_keeps_the_counts_its_done_steps_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resumed: bool
) -> None:
    """A speaker saga's steps save their counts in the row's `detail`, and a step done in
    the copy does not run again to count them: the rerun past those steps starts from the
    trusted row's detail, and status reports its counts once the saga verifies. A rerun
    of every step starts its own."""
    from server.erasure.app.handlers import _detail_counts, _detail_of
    from server.erasure.app.speaker_saga import SPEAKER_STEP_NAMES

    detail = json.dumps({"counts": {"turns_removed": 1}, "suppressed_at": _iso(BEFORE)})
    ledger = _ledger("in_progress", list(SPEAKER_STEP_NAMES) if resumed else [])
    ledger |= {"saga_scope": "speaker", "detail": detail}
    copy = _Copy(
        monkeypatch,
        _copy(RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [ledger])),
    )
    identifiers = {"emails": ["a" * 64], "slack_user_ids": [], "speaker_names": []}
    scope = {"v": "speaker:v1", "namespaces": ["n"], "identifiers": identifiers}
    scope |= {"preview_sha256": "b" * 64}
    entry = _erasure(AFTER) | {"scope_type": "speaker", "scope_value": json.dumps(scope)}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    ((_, kwargs),) = copy.issued
    row = kwargs["row"]
    if resumed:
        assert set(SPEAKER_STEP_NAMES) <= kwargs["previously_completed"]
        assert row["detail"] == detail and _detail_counts(_detail_of(row))["turns_removed"] == 1
    else:
        assert row["detail"] == ""


def test_a_rerun_that_does_not_complete_fails_its_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.erasure.app import saga

    copy = _Copy(monkeypatch, _copy())

    async def run_saga(**_: Any) -> Any:
        return SimpleNamespace(status="failed", residue_count=2, failure_reason="verify.residue")

    monkeypatch.setattr(saga, "run_saga", run_saga)
    assert _run(_record(tmp_path, _erasure(AFTER)), apply=True, ch=copy.ch) == 1
    assert ": failed: the saga ended failed: verify.residue" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("deployment", "point", "offline", "why"),
    [
        ("d-other", POINT, "", "the record is of deployment 'd-other'"),
        (DEPLOYMENT, NOW + timedelta(seconds=1), "", "is later than the record's export"),
        (DEPLOYMENT, NOW - timedelta(days=90), "", "--past-erasure-window"),
        (DEPLOYMENT, POINT, "recent", "a worker reported a pass within two workers-lease"),
        (DEPLOYMENT, POINT, "unread", "the workers' last passes or the processes' heartbeats"),
        (DEPLOYMENT, POINT, "serving", "these processes beat within the live window: blue"),
    ],
)
def test_the_apply_refuses_what_it_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    deployment: str,
    point: datetime,
    offline: str,
    why: str,
) -> None:
    from server.core import instances
    from server.knowledge.store import connected_accounts

    copy = _Copy(monkeypatch, _copy())

    async def workers_recent(ch: Any = None) -> int:
        if offline == "unread":
            raise RuntimeError("worker_status unread")
        return 1 if offline == "recent" else 0

    async def read_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return [{"label": "blue", "instance_id": "i-1"}] if offline == "serving" else []

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", workers_recent)
    monkeypatch.setattr(instances, "read_live", read_live)
    path = _record(tmp_path, _delete(AFTER), deployment=deployment)
    copy.heads = {"k1": _head(1)}
    assert _run(path, apply=True, ch=copy.ch, point=point) == 2
    assert copy.issued == []
    assert why in capsys.readouterr().err


def test_the_apply_refuses_a_file_that_is_not_a_record_and_a_bad_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other.jsonl"
    other.write_text('{"format": "something-else"}\n')
    assert _run(other, apply=False, ch=RecordingCH()) == 2
    assert "is not a record" in capsys.readouterr().err
    args = ["restore-carry", "apply", "--file", str(other), "--point", "yesterday"]
    with pytest.raises(SystemExit):  # the backup's end is required
        app.main(args)
    assert "--backup-end" in capsys.readouterr().err
    assert app.main([*args, "--backup-end", _iso(POINT)]) == 2
    assert "--point 'yesterday' is not an ISO 8601 time" in capsys.readouterr().err
    args = [*args[:-1], _iso(POINT), "--backup-end", "later"]
    assert app.main(args) == 2
    assert "--backup-end 'later' is not an ISO 8601 time" in capsys.readouterr().err
    record = _record(tmp_path)
    early = POINT - timedelta(seconds=1)
    assert _run(record, apply=False, ch=RecordingCH(), backup_end=early) == 2  # before it
    assert "--backup-end is earlier than --point" in capsys.readouterr().err
    late = NOW + timedelta(seconds=1)  # after the export, which followed the backup
    assert _run(record, apply=False, ch=RecordingCH(), backup_end=late) == 2
    assert "--backup-end is later than the record's export" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("cut", "why"),
    [
        (lambda lines: lines[:-1], "without its end line"),
        (lambda lines: [*lines[:-2], lines[-1]], "end line counts 1 entries, the file holds 0"),
        (
            lambda lines: [*lines[:-1], '{"kind": "memory_delete", "at": "not a ti', lines[-1]],
            ":3 is not an entry",
        ),
        (lambda lines: [lines[0], lines[1].replace("+00:00", ""), lines[2]], ":2 is not an entry"),
        (
            lambda lines: [lines[0].replace('"erasures_from"', '"from"'), *lines[1:]],
            ":1 is not the header",
        ),
        (
            lambda lines: [lines[0].replace('"exported_at"', '"at"'), *lines[1:]],
            ":1 is not the header",
        ),
    ],
)
def test_the_apply_refuses_a_record_cut_off_or_unread_before_issuing_anything(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    cut: Any,
    why: str,
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    path = _record(tmp_path, _delete(AFTER))
    path.write_text("\n".join(cut(path.read_text().splitlines())) + "\n")
    assert _run(path, apply=True, ch=copy.ch) == 2
    assert copy.issued == [] and why in capsys.readouterr().err


def test_an_export_applied_to_a_copy_issues_its_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The record the export writes is the one the apply reads: its entries, of a time
    the store answered, issue in a copy from before them."""
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(_store(), out)) == 0
    point = datetime(1999, 12, 31, tzinfo=UTC)
    header, *entries = out.read_text().splitlines()
    held = json.loads(header) | {"erasures_from": _iso(point - timedelta(days=1))}
    held |= {"sessions_from": _iso(point - timedelta(days=1))}  # proved from before it
    out.write_text("\n".join([json.dumps(held), *entries]) + "\n")
    grant = _grants(datetime(1999, 1, 1))
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.namespace_grants FINAL", grant)))
    copy.heads = {"k1": _head(1)}
    # The copy's directory holds the account and the alias its saga found naming it.
    copy.tied, copy.own_aliases = {"u1": []}, {"u1": ["u1@alias.example"]}
    assert (
        asyncio.run(
            restore_carry.apply_record(out, point, backup_end=point, apply=True, ch=copy.ch)
        )
        == 0
    )
    assert copy.names() == [
        "erasure",
        "memory.delete",
        "redaction",
        "refusals",
        "blacklist.add",
        "grants.revoke",
    ]


def test_an_unhashed_tombstone_is_recorded_when_a_point_refusal_holds_its_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A row stored with no hash of its value (written before the column, or restored
    from a snapshot entry without one) keeps the placeholder on its tombstone, while the
    delete's refusal holds the hash of the value. A redaction of the tombstone replaces
    the value that hash names, and the tombstone is recorded whatever its value. The
    tombstones are read a page at a time, after the last key of the page before, each
    page's refusals in one read, and each page's calls in one: a tombstone only its
    value's refusal matched is unproven unless a call of its writer's asked for it from
    its second on, a redacted one too."""
    from server.core.hashing import sha256_value
    from server.memory.domain.redaction_lineage import REDACTED_VALUE

    def tombstone(
        key: str, value: str, scrubbed: bool = False, at: datetime = datetime(2000, 1, 1)
    ) -> dict[str, Any]:
        return {
            "namespace": "n",
            "agent": "a",
            "user_id": "u1",
            "session_id": "-",
            "memory_key": key,
            "memory_id": uuid.UUID(int=int(key[1:])),
            "version": 3,
            "swept": "",
            "tombstoned_at": at,
            "source_trace": "",
            "served": value if scrubbed else json.dumps(value),
            "scrubbed": scrubbed,
            "hidden": False,
            "moved_to": "",
        }

    stored = [tombstone("k1", "deleted"), tombstone("k2", "expired")]
    stored.append(tombstone("k3", "removed"))
    stored.append(tombstone("k4", REDACTED_VALUE, scrubbed=True))
    keys = ("namespace", "agent", "user_id", "session_id", "memory_key", "version")

    def page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        after = tuple(params["after"])
        return [r for r in stored if tuple(r[c] for c in keys) > after][: params["page"]]

    asked: list[list[tuple[str, ...]]] = []

    def held(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked.append(params["keys"])
        columns = ("namespace", "agent", "user_id", "session_id", "digest")
        refused = (sha256_value("deleted"), sha256_value("removed"))
        deleted = [k for k in params["keys"] if k[4] in refused]
        return [dict(zip(columns, k, strict=True)) for k in deleted]

    monkeypatch.setattr(restore_carry, "_UNHASHED_PAGE", 2)
    ch = _instances(_authority(RecordingCH()))
    ch.on("FROM loom.org_directory", [])
    ch.on("toString(digest) AS digest FROM loom.memory_refusals", held)
    ch.on("FROM loom.erasure_requests", [])
    ch.on("SELECT DISTINCT org FROM (", [{"org": "o"}])
    ch.on("AS fingerprints", [])
    called: list[dict[str, Any]] = []
    calls = [{"namespace": "n", "user_id": "u1", "memory_key": "k1", "agent": "a"}]
    calls[0] |= {"session_id": "-", "calls": [_unanswered("2000-01-01 00:00:00")]}

    def delete_calls(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        called.append(params)
        return calls

    ch.on("event_type = 'memory.delete'", delete_calls)
    ch.on("content_sha256 IN ('', '0') AS scrubbed", page)
    ch.on("AS next_shared_version", [])
    ch.on("FROM loom.memory_versions", [])
    ch.on("FROM loom.audit_log", [])
    ch.on("FROM loom.blacklist FINAL", [])
    ch.on("FROM loom.namespace_grants FINAL", [])
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    entries = [json.loads(line) for line in out.read_text().splitlines()[1:-1]]
    assert [(e["kind"], e["memory_key"]) for e in entries] == [
        ("memory_delete", "k1"),
        ("memory_delete", "k3"),
        ("memory_delete", "k4"),
    ]
    assert "served" not in entries[0] and entries[0]["at"] == "2000-01-01T00:00:00+00:00"
    assert entries[0]["memory_id"] == str(uuid.UUID(int=1))
    assert "sha" not in entries[0] and "scrubbed" not in entries[0]
    assert [e["memory_key"] for e in entries if e.get("unproven")] == ["k3", "k4"]
    # One read of the calls a page of entries, of the keys only a refusal matched.
    named = [("n", "u1", "k1"), ("n", "u1", "k3"), ("n", "u1", "k4")]
    assert [sorted(c["keys"]) for c in called] == [named]
    assert [len(part) for part in asked] == [2, 2]
    assert asked[0][0] == ("n", "a", "u1", "-", sha256_value("deleted"))
    pages = [s.params["after"] for s in ch.statements("IN ('', '0') AS scrubbed")]
    assert pages[1:] == [("n", "a", "u1", "-", "k2", 3), ("n", "a", "u1", "-", "k4", 3)]

    # The org list reads the tombstones' table too: a sweep records no refusal.
    (orgs,) = ch.statements("SELECT DISTINCT org FROM (")
    assert "FROM loom.memory_versions" in orgs.sql and "FROM loom.memory_refusals" in orgs.sql

    def unproven(name: str) -> list[str]:
        assert asyncio.run(restore_carry.export(ch, tmp_path / name)) == 0
        lines = (tmp_path / name).read_text().splitlines()[1:-1]
        return [e["memory_key"] for e in map(json.loads, lines) if e.get("unproven")]

    # A call of k3 before its tombstone asked for an earlier value; one after it proves it.
    calls.append(calls[0] | {"memory_key": "k3", "calls": [_unanswered("1999-12-31 23:59:59")]})
    assert unproven("before.jsonl") == ["k3", "k4"]
    calls[-1]["calls"] = [_unanswered("2000-01-01 00:00:02")]
    assert unproven("after.jsonl") == ["k4"]


@pytest.mark.parametrize("memory_type", ["semantic", "decision"])
def test_a_carried_sweep_tombstone_keeps_the_sweeps_marker_and_retires_what_a_sweep_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, memory_type: str
) -> None:
    """A sweep tombstones its rows, their search rows and a kind's records, and retires
    nothing else derived from them: the apply carries it as a clear, with the records of
    the kind it swept, below its version, and the trace names that kind apart from a
    delete's types, so a later export carries no wider reach."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    calls: list[dict[str, Any]] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> int:
        calls.append(kwargs)
        return 11

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads["k2"] = _head(1)
    marker = {"swept": "blacklist.sweep:p-1", "memory_type": memory_type}
    swept = [_delete(AFTER, k) | marker for k in ("k1", "k2")]
    assert _run(_record(tmp_path, *swept), apply=True, ch=copy.ch) == 0
    # The apply's own trace on each (`carry_tombstone` announces nothing and retires
    # strictly): no type a delete removed, no chunk rule, and the sweep first removed the
    # copy's head.
    kinds = (
        {"decision": Removed(10, AFTER.replace(tzinfo=None))} if memory_type == "decision" else {}
    )
    named = f"!decision:10:{DELETED_AT}" if kinds else ""
    marked = {
        "expire_reason": "blacklist.sweep:p-1",
        "trace": f"restore-carry:{_iso(NOW)}@10/1c/{named}",
    }
    bound = {"before": AFTER.replace(tzinfo=None), "types": {}, "cleared": True}
    own = {"own_type": False, "summaries": False, "swept": kinds}
    assert calls == [marked | bound | own] * 2
    # The audit row of the op the tombstones came from, once: the sweep, naming its pattern.
    ((op, audit),) = copy.audits
    assert op == "blacklist.sweep" and audit["subject"]["pattern_id"] == "p-1"


def test_a_delete_the_record_does_not_prove_leaves_its_key_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tombstone matched by its value's refusal alone, with no mark and no call of its
    writer's that asked for it, may be an expiry's or a supersession's, which keep the
    value: the apply leaves the copy's head of its key, dry run included, names the
    record's line, and exits 3. A proven delete of another key in the same record is
    carried, the unproven one names no trace of the apply's tombstones, and a proven
    delete of the same key that removes its head still carries."""
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1), "k2": _head(1)}
    unproven = _delete(AFTER, "k1", version=12) | {"unproven": True}
    path = _record(tmp_path, unproven, _delete(AFTER, "k2"))
    for apply in (False, True):
        copy.issued.clear()
        assert _run(path, apply=apply, ch=copy.ch) == 3
        out, err = capsys.readouterr()
        assert "not carried: no mark and no call of its writer's in the store's audit" in out
        assert "delete the key line 2 of the record names if its writer did" in out
        assert "1 keys are left that the record does not prove a delete of" in err
        assert copy.names() == (["memory.delete"] if apply else [])
    ((_, head),) = copy.issued
    assert head is copy.heads["k2"]
    assert restore_carry._newest_deletes(path)[0] == {("o", "n", "a", "u1", "-", "k2"): (10, None)}
    # Its key tombstoned in the copy since: nothing is left.
    copy.heads["k1"] = _head(1, tombstoned=True)
    assert _run(path, apply=True, ch=copy.ch) == 0
    # A later delete of the key the record proves removes the head the entry would leave.
    copy.heads["k1"] = _head(1)
    later = _record(tmp_path, unproven | {"version": 3}, _delete(AFTER, "k1", version=5))
    copy.issued.clear()
    assert _run(later, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert "skipped: a delete of the key the record proves removes the copy's head" in out
    assert copy.names() == ["memory.delete"]


# The trace of an apply's tombstone for a delete of version 10 at AFTER, `_delete`'s, over
# the copy's head at v1, `_head(1)`.
DELETED_AT = int(AFTER.timestamp())
TRACE = f"restore-carry:{_iso(NOW)}@10/1/semantic:10:{DELETED_AT}"
# And as an apply writes it, with how the deletes retired the key's chunks: a memory.delete
# at AFTER took every chunk of the key then.
APPLIED = f"{TRACE}/:{DELETED_AT}"
# And of a key a sweep alone removed, which retired no type's rows, and of one a sweep
# removed first and a delete after.
SWEPT = f"restore-carry:{_iso(NOW)}@10/1c/"
SWEPT_FIRST = f"restore-carry:{_iso(NOW)}@10/1c/semantic:10:{DELETED_AT}/:{DELETED_AT}"


def test_no_caller_writes_the_apply_trace_and_no_later_version_carries_it() -> None:
    import pydantic

    from server.memory.api.models_crud import MemorySetInput
    from server.memory.domain import delete_marks

    deleted = AFTER.replace(tzinfo=None)
    semantic = {"semantic": Removed(10, deleted)}
    assert delete_marks.restore_carry_trace(_iso(NOW), 10, None, 1, semantic) == TRACE
    assert delete_marks.restore_carry_delete(TRACE) == (10, None)
    # The copy's head a tombstone was written over, whose text it holds, and each type of
    # the rows the deletes removed with the last delete of it, by which a record of the
    # copy names the delete.
    assert delete_marks.restore_carry_copied(TRACE) == 1
    assert delete_marks.restore_carry_removed(TRACE) == semantic
    two = semantic | {"decision": Removed(4, deleted - timedelta(seconds=5))}
    exact = delete_marks.restore_carry_trace(_iso(NOW), 10, 4, 3, two)
    decision = f"decision:4:{DELETED_AT - 5}"
    assert exact == f"restore-carry:{_iso(NOW)}@10:4/3/{decision},semantic:10:{DELETED_AT}"
    assert delete_marks.restore_carry_delete(exact) == (10, 4)
    assert delete_marks.restore_carry_copied(exact) == 3
    assert delete_marks.restore_carry_removed(exact) == two
    # A type is any string: one that holds what the trace is read by reads back whole.
    odd = {t: Removed(10, deleted) for t in ("meeting-notes", "a,b", "x@y/z", "c:d", "50%", "")}
    named = delete_marks.restore_carry_trace(_iso(NOW), 10, None, 1, odd)
    assert delete_marks.restore_carry_delete(named) == (10, None)
    assert delete_marks.restore_carry_copied(named) == 1
    assert delete_marks.restore_carry_removed(named) == odd
    empty = delete_marks.restore_carry_trace(_iso(NOW), 10, None, 0, {"": Removed(10, deleted)})
    assert empty == f"restore-carry:{_iso(NOW)}@10/0/:10:{DELETED_AT}"
    assert delete_marks.restore_carry_removed(empty) == {"": Removed(10, deleted)}
    unnamed = f"restore-carry:{_iso(NOW)}"
    # None: the key's deletes were all clears, which removed no type's derived rows.
    cleared = delete_marks.restore_carry_trace(_iso(NOW), 10, None, 1, {})
    assert cleared == f"{unnamed}@10/1/"
    assert delete_marks.restore_carry_delete(cleared) == (10, None)
    assert delete_marks.restore_carry_removed(cleared) == {}
    assert delete_marks.restore_carry_chunks(cleared) is None
    # How the deletes retired the key's chunks: the version the newest of them checked, and
    # when a memory.delete took every chunk of the key, each empty for none.
    for rule, named_rule in (
        (delete_marks.ChunkRule(None, deleted), f"/:{DELETED_AT}"),
        (delete_marks.ChunkRule(4, None), "/4:"),
        (delete_marks.ChunkRule(4, deleted - timedelta(seconds=5)), f"/4:{DELETED_AT - 5}"),
    ):
        ruled = delete_marks.restore_carry_trace(_iso(NOW), 10, None, 1, semantic, chunks=rule)
        assert ruled == f"{TRACE}{named_rule}"
        assert delete_marks.restore_carry_chunks(ruled) == rule
        assert delete_marks.restore_carry_removed(ruled) == semantic
    assert delete_marks.restore_carry_chunks(TRACE) is None
    # The kinds whose records a sweep retired, after a `!` and apart from the deletes'
    # types: a kind both removed reads back in each.
    kinds = {"decision": Removed(4, deleted - timedelta(seconds=5))}
    swept = delete_marks.restore_carry_trace(_iso(NOW), 10, None, 1, two, swept=kinds)
    assert swept == f"{exact.replace('@10:4/3/', '@10/1/')},!{decision}"
    assert delete_marks.restore_carry_removed(swept) == two
    assert delete_marks.restore_carry_swept(swept) == kinds
    alone = delete_marks.restore_carry_trace(_iso(NOW), 10, None, 1, {}, swept=kinds)
    assert alone == f"{unnamed}@10/1/!{decision}"
    assert delete_marks.restore_carry_removed(alone) == {}
    assert delete_marks.restore_carry_swept(alone) == kinds
    assert delete_marks.restore_carry_swept(TRACE) == {}
    assert delete_marks.restore_carry_swept("memory.delete_version:10") == {}
    for malformed in (
        f"{unnamed}@10/1/!{decision},semantic:10:{DELETED_AT}",  # the swept kinds go last
        f"{unnamed}@10/1/!{decision},!{decision}",
        f"{unnamed}@10/1/!!{decision}",
        unnamed,
        f"{unnamed}@10",
        f"{TRACE}/",
        f"{TRACE}/4",
        f"{TRACE}/x:",
        f"{TRACE}/:{DELETED_AT}/",
        f"{TRACE},",
        f"{unnamed}@10/",
        f"{unnamed}@10:/3",
        f"{unnamed}@10/1",
        f"{unnamed}@10/1/,",
        f"{unnamed}@10/1/semantic",
        f"{unnamed}@10/1/semantic:10",
        f"{unnamed}@10/1/semantic:x:{DELETED_AT}",
        f"{unnamed}@10/1/{DELETED_AT}/semantic",  # the time apart from the types
        f"{unnamed}@10/1/semantic:10:{DELETED_AT},semantic:10:{DELETED_AT}",
        f"{unnamed}@10/1/meeting%2dnotes:10:{DELETED_AT}",
    ):
        assert delete_marks.restore_carry_delete(malformed) is None, malformed
        assert delete_marks.restore_carry_copied(malformed) is None, malformed
        assert delete_marks.restore_carry_removed(malformed) is None, malformed
    # The history row of a redaction of a version the copy lacked names the record schemas
    # and the shared copies the record names, read back whole; it names no delete.
    kept = delete_marks.CarriedRedaction(("decision",), (("s/1", 3, 5), ("a,b", 1, 0)))
    redaction = delete_marks.restore_carry_redaction_trace(_iso(NOW), kept)
    assert redaction == f"restore-carry:{_iso(NOW)}@redaction/decision/a%2Cb:1:0,s%2F1:3:5"
    assert delete_marks.restore_carry_redaction(redaction) == kept._replace(
        shared=(("a,b", 1, 0), ("s/1", 3, 5))
    )
    assert delete_marks.restore_carry_delete(redaction) is None
    assert delete_marks.restore_carry_redaction(TRACE) is None
    for malformed in (
        f"{unnamed}@redaction/",
        f"{unnamed}@redaction//s1:3",
        f"{unnamed}@redaction//s1:x:5",
    ):
        assert delete_marks.restore_carry_redaction(malformed) is None, malformed
    assert delete_marks.carried_trace(redaction) == ""
    assert delete_marks.restore_carry_delete("memory.delete_version:10") is None
    assert delete_marks.delete_version_checked("memory.delete_version:10") == 10
    assert delete_marks.delete_version_checked("memory.withdraw_version:10") is None
    assert delete_marks.delete_version_checked(TRACE) is None
    with pytest.raises(pydantic.ValidationError, match="may not start with 'restore-carry:'"):
        MemorySetInput(
            org="o", namespace="n", agent="a", memory_key="k", value="v", source_trace=TRACE
        )
    assert delete_marks.carried_trace(TRACE) == delete_marks.copied_trace(TRACE) == ""


def _carry_log(rows: list[dict[str, str]]) -> RecordingCH:
    """A copy whose audit rows that say an apply of the record finished a carry, a key's
    delete or a sweep's pattern in a namespace, are `rows` as they stand at each read."""
    blank: dict[str, Any] = dict.fromkeys(restore_carry._CARRIED_KEY, "") | {"last": NOW}
    return _copy(
        RecordingCH().on("'blacklist.sweep')", lambda sql, params: [blank | r for r in rows])
    )


@pytest.mark.parametrize(
    ("shadow", "columns"),
    [
        (False, {}),
        (False, {"reach_removed": ["group:eng"]}),
        (True, {"label_set_id": 7, "reach_removed": ["group:eng"]}),
    ],
    ids=["unlabelled", "a removal", "a shadow row"],
)
def test_the_audit_row_of_a_carried_delete_or_redaction_takes_the_label_of_its_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shadow: bool, columns: dict[str, Any]
) -> None:
    """A reader the label of a row leaves out is not served an audit row that names it: an
    apply has no request to note the label, so its rows take it from the copy's, and are
    filed under the target, as the op's own are."""
    from server.core import audit_label, naming

    stored = naming.shadow_of("n") if shadow else "n"
    deleted = _delete(AFTER, "k1", 10) | {"namespace": stored}
    redacted = _redaction(AFTER) | {"namespace": stored}
    held = _versions(None)
    ch = RecordingCH().on("FROM loom.memory FINAL", [])
    ch.on(
        "AND (memory_id, version) IN", lambda sql, params: [r | columns for r in held(sql, params)]
    )
    copy = _Copy(monkeypatch, _copy(ch))
    head = SimpleNamespace(**vars(_head(3)), **columns)
    copy.heads, copy.shadowed = ({}, {"k1": head}) if shadow else ({"k1": head}, {})
    assert _run(_record(tmp_path, deleted, redacted), apply=True, ch=copy.ch) == 0
    assert [op for op, _ in copy.audits] == ["memory.delete", "memory.redact"]
    label = {"input_namespaces": [], "label_set_id": 0, "reach_removed": []} | columns
    for _, row in copy.audits:
        assert row["namespace"] == "n"
        expected = [{"namespace": stored, **label}] if columns else []
        assert row["subject"][audit_label.FIELD] == expected


@pytest.mark.parametrize(
    ("held", "readers"),
    [(False, []), (True, []), (True, ["user:erin"])],
    ids=["lacked", "held with no label", "held with readers alone"],
)
def test_the_rows_of_a_labelled_version_the_copy_lacks_take_the_record_s_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: bool, readers: list[str]
) -> None:
    """The store's row of a redacted version, and of a deleted one, carries a removal. The
    copy lacks both: the history rows the apply keeps of them, and the redaction's audit
    row, carry the removal, so no reader it hides the store's row from is served them, and
    those history rows name each row's writer and class. Where the copy holds the version
    with no label, though it names readers, the audit row carries it too."""
    import server.memory.store as memory_repo
    from server.core import audit_label
    from server.memory.app import handlers

    label = {"reach_removed": ["group:eng"]}
    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    ch = RecordingCH().on("AS lowest FROM loom.memory_embeddings", [key | {"lowest": 3}])
    if not held:
        ch.on("AND (memory_id, version) IN", [])
    elif readers:
        rows = _versions(None)
        ch.on(
            restore_carry._COPY_VERSIONS,
            lambda sql, params: [r | {"readers": readers} for r in rows(sql, params)],
        )
    copy = _Copy(monkeypatch, _copy(ch))

    async def one(*_: Any, **__: Any) -> int:
        return 1

    monkeypatch.setattr(handlers, "retire_headless", one)
    for cache in ("llm_response_cache", "code_answers", "ask_precedents"):
        monkeypatch.setattr(memory_repo, f"delete_{cache}_by_key", one)
    deleted = {"label": label, "actor": "agent:bot", "source_class": "external"}
    redacted = {"label": label, "actor": "human:ana", "source_class": "asserted"}
    record = _record(tmp_path, _delete(AFTER) | deleted, _redaction(AFTER) | redacted)
    assert _run(record, apply=True, ch=copy.ch) == 0
    assert copy.kept_labels == ([label] if held else [label, label])
    writers = {("agent:bot", "external")} | (set() if held else {("human:ana", "asserted")})
    assert set(copy.kept_writers) == writers
    assert len(copy.tombstones) == 1 and len(copy.redacted) == (0 if held else 1)
    ((op, row),) = copy.audits
    assert op == "memory.redact"
    whole = {"input_namespaces": [], "label_set_id": 0, **label}
    assert row["subject"][audit_label.FIELD] == [{"namespace": "n", **whole}]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_removed_row_s_label_goes_from_the_store_to_the_rows_an_apply_keeps(
    tmp_path: Path,
) -> None:
    """On clickhouse-local. The store holds a redacted version and two tombstones, a
    refused delete's and one of a value stored with no hash, each labelled: the export's
    reads name each label, the rows an apply keeps of the first two hold it, and an export
    of the copy names it again. An unlabelled version's entry has none. So too each row's
    writer and class: a reader of the copy would take a row that names no class for text
    copied from outside Loom."""
    from server.core.hashing import sha256_value
    from server.memory.domain.delete_marks import (
        RESTORE_CARRY_TRACE,
        WITHDRAW_VERSION_TRACE,
        Removed,
        restore_carry_trace,
    )
    from server.memory.domain.expire_reasons import (
        ANONYMIZED_REASON,
        ANONYMIZED_SHA,
        ANONYMIZED_VALUE,
        SWEEP_REASON_PREFIX,
    )
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    shadow, at = "ns1~derived", datetime(2026, 1, 2)
    label = {
        "input_namespaces": ["other", "user:erin"],
        "label_set_id": 7,
        "reach_removed": ["other#1:holders"],
        "readers": ["human:erin"],
    }
    classes = {"k1": "asserted", "k2": "derived", "k3": "external", "k4": ""}
    wrote = {k: {"actor": f"human:of-{k}", "source_class": c} for k, c in classes.items()}
    gone = {"tombstoned_at": "2026-01-02 00:00:00"}
    mark = {"redacted_at": "2026-01-02 00:00:00", "redaction_reason": "leak|human:erin"}
    rows = [
        _version_row(shadow, "k1", _M, 4, "a" * 64, **mark, **label, **wrote["k1"]),
        _version_row("ns1", "k2", _N, 1, "a" * 64, **mark, **wrote["k2"]),
        _version_row(shadow, "k3", _N, 6, sha256_value("text b"), **gone, **label, **wrote["k3"]),
        _version_row(shadow, "k4", _N, 2, "0", **gone, **label, **wrote["k4"]),
    ]
    who = {"agent": "a", "user_id": "u", "session_id": "-"}
    refusal = {"org": "o", "namespace": shadow, "scope_kind": "identity", "scope_value": shadow}
    refusal |= {**who, "kind": "value", "units": 1, "digest": sha256_value("text b"), "actor": "x"}
    redactions = restore_carry._REDACTIONS.format(
        served=SERVED_VALUE,
        quotes=redaction.QUOTES_DIGEST,
        terms=redaction.TERMS_DIGEST,
        ends=restore_carry._REDACTION_ENDS,
    )
    params: dict[str, Any] = {
        "org": "o",
        "anonymized": ANONYMIZED_REASON,
        "anonymized_sha": ANONYMIZED_SHA,
        "anonymized_value": json.dumps(ANONYMIZED_VALUE),
        "sweep": SWEEP_REASON_PREFIX,
        "carried": RESTORE_CARRY_TRACE,
        "withdrawn": WITHDRAW_VERSION_TRACE,
        "by_max": REDACTED_BY_MAX,
        "reason_max": REASON_MAX,
    }
    tables = [clickhouse_local.ddl(t) for t in (*_TABLES, "memory_refusals")]
    writers: list[dict[str, Any]] = []

    async def labels(ch: Any) -> dict[str, Any]:
        found = {}
        writers.append(named := {})
        for r in await ch.query_all(redactions, params):
            entry, _ = restore_carry._redaction_entry("o", dict(r))
            found[entry["memory_key"]] = entry.get("label")
            named[entry["memory_key"]] = {c: entry[c] for c in restore_carry._WRITER_COLUMNS}
            assert not set(restore_carry._LABEL_COLUMNS) & set(entry)
        unhashed = restore_carry._UNHASHED.format(served=SERVED_VALUE)
        page = {"after": ("", "", "", "", "", 0), "page": 10}
        for sql, more in ((restore_carry._DELETES, {}), (unhashed, page)):
            for r in await ch.query_all(sql, params | more):
                entry = restore_carry._delete_entry("o", dict(r), True)
                found[entry["memory_key"]] = entry.get("label")
                named[entry["memory_key"]] = {c: entry[c] for c in restore_carry._WRITER_COLUMNS}
                assert not set(restore_carry._LABEL_COLUMNS) & set(entry)
        return found

    async def carried() -> tuple[dict[str, Any], dict[str, Any]]:
        (tmp_path / "store").mkdir()
        (tmp_path / "copy").mkdir()
        store = clickhouse_local.KeptCH(tmp_path / "store", *tables)
        store.create(
            *(_insert("memory_versions", r) for r in rows),
            _insert("memory_refusals", json.dumps(refusal)),
        )
        exported = await labels(store)
        copy = clickhouse_local.KeptCH(tmp_path / "copy", *tables)
        await redaction.keep_history_redaction(
            ("o", shadow, "a", "u", "-", "k1"),
            _M,
            4,
            content_sha256="a" * 64,
            at=at,
            reason="leak|human:erin",
            trace=f"{RESTORE_CARRY_TRACE}2026-01-03T00:00:00+00:00@redaction//",
            label=exported["k1"],
            **writers[0]["k1"],
            ch=copy,
        )
        trace = restore_carry_trace(
            "2026-01-03T00:00:00+00:00", 6, None, 0, {"semantic": Removed(6, at)}
        )
        assert await redaction.keep_history_tombstone(
            ("o", shadow, "a", "u", "-", "k3"),
            _N,
            6,
            memory_type="semantic",
            expire_reason="",
            at=at,
            trace=trace,
            label=exported["k3"],
            **writers[0]["k3"],
            ch=copy,
        )
        return exported, await labels(copy)

    exported, again = asyncio.run(carried())
    assert exported == {"k1": label, "k2": None, "k3": label, "k4": label}
    assert again == {"k1": label, "k3": label}
    assert writers == [wrote, {k: wrote[k] for k in ("k1", "k3")}]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_an_apply_s_audit_row_is_read_under_the_name_its_row_is_stored_under(
    tmp_path: Path,
) -> None:
    """On clickhouse-local: one key live under the target and under its derived shadow, each
    with an apply's audit row, both filed under the target. The label names the shadow, so
    each read tells the two apart: the carries an apply finished, the kept heads and the
    shared copies a later export reads."""
    from server.core import audit_label, naming
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    shadow = naming.shadow_of("n")
    label = audit_label.subject_field({"label_set_id": 7}, namespace=shadow)
    who = {"agent": "a", "user_id": "u", "session_id": "-", "memory_key": "k1"}

    def audit(op: str, at: int, subject: dict[str, Any]) -> str:
        row = {"ts": f"2026-01-02 00:00:0{at}.000", "event_type": op, "org": "o", "namespace": "n"}
        subject = {**subject, "restore_carry": True}
        row |= {"actor": "x", "subject": json.dumps(subject), "request_id": ""}
        return _insert("audit_log", json.dumps(row))

    def redact(mid: str, copy: str) -> dict[str, Any]:
        shared = {"shared_source": f"o/n/a/u/-/{copy}", "shared": [[copy, 1, 0]]}
        return {"memory_id": mid, "version": 2, "redacted_by": "human:erin", **shared}

    setup = [clickhouse_local.ddl(t) for t in ("memory", "memory_versions", "audit_log")]
    setup += [
        _insert(t, _version_row(ns, "k1", mid, 2, "a" * 64))
        for t in ("memory", "memory_versions")
        for ns, mid in (("n", _M), (shadow, _N))
    ]
    setup += [
        audit("memory.delete", 1, who),
        audit("memory.delete", 2, {**who, **label}),
        audit("memory.redact", 3, redact(_M, "s1")),
        audit("memory.redact", 4, {**redact(_N, "s2"), **label}),
    ]
    keys = [("memory.delete", ns, "a", "u", "-", "k1", "") for ns in ("n", shadow)]
    since = {"org": "o", "exported": datetime(2026, 1, 1), "keys": keys}
    carried = clickhouse_local.run(setup, restore_carry._CARRIED_BY_APPLY, since)
    assert {r["namespace"]: r["last"][-6:] for r in carried} == {"n": "01.000", shadow: "02.000"}
    digests = {"quotes": redaction.QUOTES_DIGEST, "terms": redaction.TERMS_DIGEST}
    sql = restore_carry._KEPT_HEADS.format(served=SERVED_VALUE, **digests)
    kept = clickhouse_local.run(setup, sql, {"org": "o", "reason": restore_carry.KEPT_REASON})
    assert {(r["namespace"], r["memory_id"]) for r in kept} == {("n", _M), (shadow, _N)}
    shared = clickhouse_local.run(setup, restore_carry._APPLY_SHARED, {"org": "o"})
    assert {(r["namespace"], r["source"][-2:]) for r in shared} == {("n", "s1"), (shadow, "s2")}


def test_a_tombstone_an_earlier_apply_stopped_after_is_finished_and_then_trusted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tombstone whose writer stopped before the rows derived from its value were
    retired, or before its audit row, is finished by the next apply; once its row is
    written, a later apply leaves it."""
    from server.memory.app import handlers

    carried: list[dict[str, str]] = []
    copy = _Copy(monkeypatch, _carry_log(carried))
    retired: list[Any] = []

    async def retire_tombstoned(tombstone: Any, **_: Any) -> None:
        retired.append(tombstone)

    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    tombstone = _head(11, tombstoned=True, source_trace=APPLIED)
    copy.heads = {"k1": tombstone}
    path = _record(tmp_path, _delete(AFTER, "k1", 10))
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert "skipped" not in capsys.readouterr().out and not retired
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert retired == [tombstone] and copy.names() == []
    assert "v10 at " + _iso(AFTER) + ": issued: finished an earlier apply's tombstone" in (
        capsys.readouterr().out
    )
    ((op, audit),) = copy.audits
    assert op == "memory.delete" and audit["subject"]["memory_key"] == "k1"
    assert audit["subject"]["restore_carry"] is True
    # A row from before the tombstone, an earlier apply's that the restore left in the
    # audit log, vouches for none of it.
    done = {"event_type": "memory.delete", "namespace": "n", "agent": "a", "user_id": "u1"}
    carried.append(done | {"session_id": "-", "memory_key": "k1", "last": BEFORE})
    retired.clear()
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert retired == [tombstone] and len(copy.audits) == 2
    capsys.readouterr()
    # Its row is in: the next apply trusts it.
    carried[0]["last"] = NOW
    retired.clear()
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert not retired and len(copy.audits) == 2
    assert ": skipped: deleted in the copy" in capsys.readouterr().out


def test_a_tombstone_of_the_backup_or_of_another_records_apply_is_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    monkeypatch.setattr(handlers, "retire_tombstoned", None)  # never called
    copy.heads = {
        "k1": _head(11, tombstoned=True),
        "k2": _head(
            11,
            tombstoned=True,
            source_trace=f"restore-carry:2000-01-01T00:00:00+00:00@10/1/semantic:10:{DELETED_AT}",
        ),
        # The record's apply wrote it for another delete of the key.
        "k3": _head(
            11,
            tombstoned=True,
            source_trace=f"restore-carry:{_iso(NOW)}@9/1/semantic:9:{DELETED_AT}",
        ),
    }
    keys = ("k1", "k2", "k3")
    path = _record(tmp_path, *(_delete(AFTER, k, 10) for k in keys))
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert capsys.readouterr().out.count(": skipped: deleted in the copy") == 3
    assert copy.audits == []


@pytest.mark.parametrize(
    ("head", "status"),
    [(_head(30), "skipped: the copy holds a later version"), (_head(10), "issued")],
)
def test_a_record_of_an_applied_copy_carries_the_delete_at_its_own_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: Any,
    status: str,
) -> None:
    """An apply tombstones a copy's v10 for a delete of v20 at a version of its own, v40.
    The record of that copy carries the delete at v20 and at its own time, which its trace
    names, not the apply's: another restore whose head is a v30 rewrite made after the
    delete keeps it, as the first record's apply does."""
    later = tmp_path / "later.jsonl"
    trace = f"restore-carry:{_iso(BEFORE)}@20/10/semantic:20:{DELETED_AT}"
    applied = {"version": 40, "source_trace": trace}
    assert asyncio.run(restore_carry.export(_store(tombstone=applied), later)) == 0
    entries = [json.loads(line) for line in later.read_text().splitlines()]
    (delete,) = [e for e in entries if e.get("kind") == "memory_delete"]
    assert delete["version"] == 20 and "source_trace" not in delete
    assert delete["at"] == _iso(AFTER)
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": head}
    assert _run(_record(tmp_path, delete | {"at": _iso(AFTER)}), apply=True, ch=copy.ch) == 0
    assert f"m-1 v20 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    assert copy.names() == ([] if status.startswith("skipped") else ["memory.delete"])


@pytest.mark.parametrize(
    ("head", "status"),
    [
        (_head(25), "skipped: the copy holds a later version"),
        (_head(20), "issued"),
        (_head(15), "issued"),
    ],
)
def test_a_delete_of_a_version_leaves_a_later_write_through_export_and_export_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: Any,
    status: str,
) -> None:
    """memory.delete_version checks v20 and tombstones the key at v30; a write it did not
    see, v25, lands above the tombstone, and the store keeps it. The record carries the
    version checked: a copy's head of v25 is kept, one of v20 or older is tombstoned with
    a trace that names v20, and a record of that copy carries v20 again, so a restore of
    another copy keeps its v25 too."""
    from server.memory.app import handlers

    store = tmp_path / "store.jsonl"
    deleted = {"version": 30, "source_trace": "memory.delete_version:20"}
    assert asyncio.run(restore_carry.export(_store(tombstone=deleted), store)) == 0

    def the_delete(path: Path) -> dict[str, Any]:
        entries = [json.loads(line) for line in path.read_text().splitlines()]
        (delete,) = [e for e in entries if e.get("kind") == "memory_delete"]
        return delete

    delete = the_delete(store)
    assert (delete["version"], delete["checked"]) == (30, 20)
    traces: list[str] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> int:
        # Bounded by the delete's time: a copy's head older than v20 lacks its chunks.
        assert kwargs["before"] == AFTER.replace(tzinfo=None)
        traces.append(kwargs["trace"])
        return 41

    copy = _Copy(monkeypatch, _copy())
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads = {"k1": head}
    assert _run(_record(tmp_path, delete | {"at": _iso(AFTER)}), apply=True, ch=copy.ch) == 0
    assert f"m-1 v30 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    if status.startswith("skipped"):
        assert traces == []
        return
    # Over the copy's head, whose version it names.
    assert traces == [
        f"restore-carry:{_iso(NOW)}@30:20/{head.version}/semantic:30:{DELETED_AT}/20:"
    ]
    later = tmp_path / "later.jsonl"
    applied = {"version": 41, "source_trace": traces[0]}
    assert asyncio.run(restore_carry.export(_store(tombstone=applied), later)) == 0
    again = the_delete(later)
    assert (again["version"], again["checked"]) == (30, 20)
    other = _Copy(monkeypatch, _copy())
    other.heads = {"k1": _head(25)}
    path = _record(tmp_path, again | {"at": _iso(AFTER)})
    assert _run(path, apply=True, ch=other.ch) == 0
    assert "skipped: the copy holds a later version" in capsys.readouterr().out
    assert traces == [
        f"restore-carry:{_iso(NOW)}@30:20/{head.version}/semantic:30:{DELETED_AT}/20:"
    ]


@pytest.mark.parametrize(
    ("order", "head", "own_type", "summaries"),
    [
        ("cleared last", 7, False, False),
        ("cleared last", 5, True, True),
        ("cleared first", 5, False, True),
    ],
)
def test_a_head_only_a_clear_removed_keeps_its_own_type_s_records_beside_another_delete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    order: str,
    head: int,
    own_type: bool,
    summaries: bool,
) -> None:
    """The store deleted k1's note at v6, wrote a decision at v7 and cleared it at v8. A
    copy whose head is the decision lost it to the clear alone, which closed no record and
    downgraded no summary: the carry retires by the note's delete and leaves the head's own
    type and the key's summaries. A copy whose head is older than v6 lost it to the note's
    delete, which did both. In the other order, a head a clear at v6 removed before a
    note's delete at v8 keeps its own type, the first removal above the head deciding, and
    its summaries go: that delete downgraded them by the key."""
    from server.memory.app import handlers

    asked: list[dict[str, Any]] = []

    async def carry_tombstone(row: Any, **kwargs: Any) -> None:
        asked.append(kwargs)

    copy = _Copy(monkeypatch, _copy())
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads = {"k1": _head(head)}
    first, second = (6, 8)
    clear = {"removed_types": []}
    note_at, clear_at = (first, second) if order == "cleared last" else (second, first)
    note = _delete(AFTER, "k1", version=note_at)
    cleared = _delete(AFTER + timedelta(seconds=2), "k1", version=clear_at) | clear
    assert _run(_record(tmp_path, note, cleared), apply=True, ch=copy.ch) == 0
    ((kwargs),) = asked
    assert (kwargs["own_type"], kwargs["summaries"], kwargs["cleared"]) == (
        own_type,
        summaries,
        False,
    )
    assert kwargs["types"] == {"semantic": Removed(note_at, AFTER.replace(tzinfo=None))}
    # The tombstone's trace names a head a clear removed first, and an export of the copy
    # carries it, so an apply of that record to another restore of the backup keeps the
    # head's own type too.
    assert (f"/{head}c/" in kwargs["trace"]) is not own_type, kwargs["trace"]
    record = tmp_path / "again.jsonl"
    applied = {"version": 9, "source_trace": kwargs["trace"], "memory_type": "decision"}
    assert asyncio.run(restore_carry.export(_store(tombstone=applied), record)) == 0
    entries = [json.loads(line) for line in record.read_text().splitlines()]
    (again,) = [e for e in entries if e.get("kind") == "memory_delete"]
    assert again.get("head_cleared") == (None if own_type else head)
    asked.clear()
    other = _Copy(monkeypatch, _copy())
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    other.heads = {"k1": _head(head)}
    assert _run(_record(tmp_path, again | {"at": _iso(AFTER)}), apply=True, ch=other.ch) == 0
    ((kwargs),) = asked
    assert (kwargs["own_type"], kwargs["summaries"]) == (own_type, summaries)


def test_a_head_between_a_delete_version_s_check_and_its_tombstone_is_removed_by_a_later_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A memory.delete_version checked v10 and tombstoned at v20; a write at v15 landed
    between them, which it put back above its tombstone and never removed. A clear at v40
    removed that head. The copy's head is v15: its first removal is the clear, by the
    version each delete removed, not by their tombstones', so its own type stays."""
    from server.memory.app import handlers

    asked: list[dict[str, Any]] = []

    async def carry_tombstone(row: Any, **kwargs: Any) -> None:
        asked.append(kwargs)

    copy = _Copy(monkeypatch, _copy())
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads = {"k1": _head(15)}
    checked = _delete(AFTER, "k1", version=20) | {"checked": 10}
    cleared = _delete(AFTER + timedelta(seconds=2), "k1", version=40) | {"removed_types": []}
    assert _run(_record(tmp_path, checked, cleared), apply=True, ch=copy.ch) == 0
    ((kwargs),) = asked
    assert kwargs["own_type"] is False


def test_a_key_deleted_twice_is_tombstoned_for_its_newest_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The store deleted k1 at v20, rewrote it at v50 and deleted it at v60. The copy's
    v10 takes one tombstone, for v60: a record of the copy carries that delete, so another
    restore whose head is the v50 rewrite tombstones it, as the first record's apply does."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    traces: list[str] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> int:
        traces.append(kwargs["trace"])
        return 61

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads = {"k1": _head(10)}
    path = _record(tmp_path, _delete(AFTER, "k1", 20), _delete(AFTER, "k1", 60))
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert traces == [f"restore-carry:{_iso(NOW)}@60/10/semantic:60:{DELETED_AT}/:{DELETED_AT}"]
    assert f"v60 at {_iso(AFTER)}: skipped: deleted in the copy" in capsys.readouterr().out
    # Its finish is the entry of its kind's: either delete of the key reads it as its own.
    copy.heads = {"k1": _head(61, tombstoned=True, source_trace=traces[0])}
    monkeypatch.setattr(handlers, "retire_tombstoned", lambda head, **_: asyncio.sleep(0))
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert "issued: finished an earlier apply's tombstone" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("shadowed", "checked", "paired"), [(5, None, True), (11, None, False), (5, 8, False)]
)
def test_a_memory_delete_carries_the_key_s_version_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    shadowed: int,
    checked: int | None,
    paired: bool,
) -> None:
    """A memory.delete tombstones the key's version under the other name of a namespace
    and its derived shadow with the one it is served (`handlers._retire_other_names`),
    and the record holds its tombstone as an unserved delete. The copy's live head of the key under the shadow,
    below the delete's version, is tombstoned first, with the trace an apply's tombstone
    of the key carries over it, and judges no summary: the carry of the key's own head
    after it does. One above the delete's version is a later write's and stays, and so
    does one beside a memory.delete_version, which tombstones its own row alone."""
    from server.core import governance_journal
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    main, shadow = _head(1), SimpleNamespace(**{**vars(_head(shadowed)), "memory_id": "m-s1"})
    written: list[tuple[Any, str, bool]] = []
    bodies: list[Any] = []
    removal = governance_journal.removal

    async def carry_tombstone(head: Any, **kwargs: Any) -> None:
        written.append((head, kwargs["trace"], kwargs["summaries"]))

    def recorded(path: str, **kwargs: Any) -> Any:
        bodies.append(kwargs["body"])
        return removal(path, **kwargs)

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    monkeypatch.setattr(governance_journal, "removal", recorded)
    copy.heads, copy.shadowed = {"k1": main}, {"k1": shadow}
    gone = [_unserved(AFTER)] if paired else []
    path = _record(tmp_path, _delete(AFTER, "k1", 10) | {"checked": checked}, *gone)
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert [head for head, _, _ in written] == ([shadow, main] if paired else [main]), out
    if not paired:
        assert f"v10 at {_iso(AFTER)}: issued\n" in out
        return
    trace = f"restore-carry:{_iso(NOW)}@10/{shadowed}/semantic:10:{DELETED_AT}/:{DELETED_AT}"
    assert written[0][1:] == (trace, False)
    assert written[1][2] is True
    assert f"v10 at {_iso(AFTER)}: issued, and {restore_carry._OTHER_NAME}\n" in out
    assert copy.history[0][0] == ("o", "n~derived", "a", "u1", "-", "k1")
    # The removal names the other name's version beside the key's, as the delete's did.
    assert bodies == [{"ids": ["m-k1", "m-s1"]}, {"ids": ["m-k1"]}]


@pytest.mark.parametrize(
    "case", ["the shared version's delete", "the kept one's", "the kept one's, no other live"]
)
def test_a_delete_and_a_person_s_kept_version_leave_each_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """One identity holds the key's shared version under the namespace and its own kept one
    under the derived shadow. A memory.delete of either leaves the other
    (`labels.Pair.others`), and one of the kept version leaves the key's run ledger and the
    summaries built from it while another version of the key is live
    (`handlers._tombstone_key`). Fails when the carry of one tombstones the other, retires
    a live version's ledger or judges its summaries, or keeps them for a key no version of
    which stays live."""
    from server.memory.app import handlers

    alone = case.endswith("no other live")
    row = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    shadow = row | {"namespace": "n~derived"}  # the kept version itself, which counts as none
    live = [{"memory_key": "k1", "version": 1} | r for r in ((shadow,) if alone else (row, shadow))]
    ch = RecordingCH().on(restore_carry._LIVE_SOURCES[:80], live)
    copy = _Copy(monkeypatch, _copy(ch))
    shared, kept = _head(1), _head(2)
    label = {"input_namespaces": ["user:u1#kept"]}
    kept.input_namespaces = label["input_namespaces"]
    written: list[tuple[Any, dict[str, Any]]] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> None:
        written.append((head, kwargs))

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads, copy.shadowed = {} if alone else {"k1": shared}, {"k1": kept}
    entry = _delete(AFTER, "k1", 10)
    if case != "the shared version's delete":
        entry |= {"namespace": "n~derived", "label": label}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    ((head, how),) = written
    assert head is (shared if case == "the shared version's delete" else kept)
    whole = case != "the kept one's"
    assert (bool(how["types"]), how["own_type"], how["summaries"]) == (whole,) * 3
    assert how["cleared"] is False  # its chunks go either way


def test_a_kept_version_s_rows_alone_go_where_the_copy_lacks_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy holds a search row of a deleted kept version and no row of it: that row
    goes, and the key's run ledger and records stay while another user's version is live."""
    from server.memory.app import handlers

    ch = RecordingCH()
    row = {"namespace": "n~derived", "agent": "a", "user_id": "u1", "session_id": "-"}
    ch.on("AS lowest FROM loom.memory_embeddings", [row | {"memory_key": "k1", "lowest": 5}])
    other = {"namespace": "n", "agent": "a", "user_id": "u2", "session_id": "-"}
    ch.on(restore_carry._LIVE_SOURCES[:80], [other | {"memory_key": "k1", "version": 1}])
    copy = _Copy(monkeypatch, _copy(ch))
    asked: list[tuple[Any, Any]] = []

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        asked.append((key, types))
        return 1

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    entry = _delete(AFTER, "k1", 10) | {"namespace": "n~derived", "memory_type": "procedural"}
    entry |= {"label": {"input_namespaces": ["user:u1#kept"]}}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert asked == [(("o", "n~derived", "a", "u1", "-", "k1"), {})]


def test_deletes_of_one_key_under_both_names_tombstone_each_version_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The store's memory.delete of the key under the namespace removed the shadow's
    version with it, and a later one of the key under the shadow, written again, removed
    that one. In one batch, whose read holds both versions live, each version takes one
    tombstone, by its own key's delete: the record's delete of the other name's key
    carries that version, and a key this run tombstoned is not tombstoned again."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    main, shadow = _head(1), _head(2)
    written: list[tuple[Any, str]] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> None:
        written.append((head, kwargs["trace"]))

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads, copy.shadowed = {"k1": main}, {"k1": shadow}
    later = _delete(AFTER, "k1", 20) | {"namespace": "n~derived"}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), later)
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert [head for head, _ in written] == [main, shadow], out
    assert [trace.split("@")[1].split("/")[:2] for _, trace in written] == [
        ["10", "1"],
        ["20", "2"],
    ]
    assert restore_carry._OTHER_NAME not in out


def _other_name_search_rows(ch: RecordingCH | None = None) -> RecordingCH:
    """A copy whose search rows of the key under the derived shadow are live below the
    delete's version, its route first: `_copy`'s answers none."""
    ch = ch or RecordingCH()
    row = {"namespace": "n~derived", "agent": "a", "user_id": "u1", "session_id": "-"}
    ch.on("AS lowest FROM loom.memory_embeddings", [row | {"memory_key": "k1", "lowest": 5}])
    return _copy(ch)


@pytest.mark.parametrize("held", ["no row", "the store's tombstone", "a later head"])
def test_a_memory_delete_retires_the_rows_of_its_version_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    held: str,
) -> None:
    """The store's memory.delete retired the search rows and chunks of the key's version
    under the other name with it. A copy that holds no row of that version, the store's
    tombstone of it, or a later write there, beside its search rows, which a backup that
    copied them before the delete holds, has them retired as a delete of a key the copy
    holds no row of, within the delete's version and time, a later head keeping its own:
    no record or run, which the key's own carry retires, and no summary. The removal names
    the store's tombstone's id beside the key's."""
    from server.core import governance_journal
    from server.memory.app import handlers
    from server.memory.app.handlers import DELETED_LABEL_TRACE

    copy = _Copy(monkeypatch, _other_name_search_rows())
    retired: list[tuple[Any, ...]] = []
    bodies: list[Any] = []
    removal = governance_journal.removal

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        retired.append((key, types, kwargs))
        return 3

    def recorded(path: str, **kwargs: Any) -> Any:
        bodies.append(kwargs["body"])
        return removal(path, **kwargs)

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    monkeypatch.setattr(governance_journal, "removal", recorded)
    copy.heads = {"k1": _head(1)}
    other = None
    if held == "the store's tombstone":
        other = _head(9, tombstoned=True, source_trace=DELETED_LABEL_TRACE)
    elif held == "a later head":
        other = _head(15)
    if other is not None:
        other.memory_id = "m-s1"
        copy.shadowed = {"k1": other}
    path = _record(tmp_path, _delete(AFTER, "k1", 10))
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    ((key, types, kwargs),) = retired
    assert (key, types) == (("o", "n~derived", "a", "u1", "-", "k1"), {}), out
    bound = {k: kwargs[k] for k in ("version", "before", "checked", "summaries", "apply")}
    assert bound == {
        "version": 10,
        "before": AFTER.replace(tzinfo=None),
        "checked": False,
        "summaries": False,
        "apply": True,
    }
    assert kwargs["head"] is (other if held == "a later head" else None)
    assert copy.names() == ["memory.delete"]  # the key's own head, tombstoned
    assert f"v10 at {_iso(AFTER)}: issued, and {restore_carry._OTHER_ROWS}\n" in out
    # The store's tombstone names the version it removed; a later head beside it stays.
    removed = held != "a later head" and other is not None
    assert bodies[0] == {"ids": ["m-k1", "m-s1"] if removed else ["m-k1"]}


def test_a_stale_summary_of_the_key_alone_retires_nothing_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tombstoned summary built from the key with a live search row is the key's own
    carry's to retire, read under both names: it is no row of the other name's version,
    and the carry there writes nothing."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    ch = RecordingCH()
    summary = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    ch.on(
        "FROM loom.memory FINAL ARRAY JOIN",
        [
            summary
            | {"memory_key": "s", "version": 9, "source": "src:k1"}
            | {"gone": 1, "redacted": 0, "flagged": 0}
        ],
    )
    copy = _Copy(monkeypatch, _copy(ch))

    async def live(keys: Any, **_: Any) -> list[dict[str, Any]]:
        return [summary | {"org": "o", "memory_key": "s", "version": 3}]

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        retired.append(key)
        return 0

    retired: list[Any] = []
    monkeypatch.setattr(memory_repo, "live_rows_for_keys", live)
    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    copy.heads = {"k1": _head(1)}
    assert _run(_record(tmp_path, _delete(AFTER, "k1", 10)), apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert retired == [], out
    assert f"v10 at {_iso(AFTER)}: issued\n" in out


@pytest.mark.parametrize(
    ("case", "judged", "left"),
    [
        ("before the delete", True, False),
        ("before the delete, flagged by an earlier one", True, False),
        ("before the delete, quoting a refused value", True, False),
        ("before an old delete", False, False),
        ("before a clear", False, False),
        ("before an entry the record does not prove", False, False),
        ("after it", False, True),
        ("after it, redacted", False, False),
        ("after it, flagged", False, True),
        ("after it, flagged, an older version under the other name live", False, False),
        ("after it, flagged, another source of it live", False, False),
        ("after it, flagged, another source removed since", False, False),
        ("after it, flagged, another source removed before", False, True),
        ("after it, a value live that the delete did not check", False, False),
        ("after it, another source of it live", False, True),
        ("after it, flagged, a person behind it", False, False),
        ("after it, the key written again", False, False),
        ("after it, another user's value of the key live", False, False),
        ("after it, the key written again later still", False, True),
    ],
)
def test_a_live_summary_a_delete_left_to_judge_is_judged_or_named(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    judged: bool,
    left: bool,
) -> None:
    """The copy holds the store's tombstone of the key at v10, or a later value, and a live
    summary built from it. Written before the delete, flagged by an earlier one or not, a
    backup copied it between the two: the carry judges it as the delete did.
    Written after the delete, it may be a later value's of the key, a live row of which says
    so, as may a value a memory.delete_version of v5 did not check, which the copy holds at
    v7, or an older version under the namespace's other name, or a copy of the deleted
    text, or a write the store kept: with no such row it is named and left, and the run
    exits 3, but one redacted since, which holds no text. So is a flagged one, a copy of one
    an earlier delete flagged maybe, unless the delete would have flagged it too: another of
    its sources is live, or went after it was written, or a person stands behind it where
    only people change such memories. A delete from before the backup's window judged its summaries
    before the backup, and a clear judges none. An apply names one it judged and could not
    flag, for it quotes a value a delete refused, and exits 3; the dry run judges none."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers
    from server.memory.store import lifecycle

    summary = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    after = case.startswith("after it")
    row = summary | {"memory_key": "s", "version": 12 if after else 3, "source": "src:k1"}
    row |= {"gone": 0, "redacted": int("redacted" in case), "flagged": int("flagged" in case)}
    live = {
        "after it, the key written again": [summary | {"version": 11}],
        "after it, another user's value of the key live": [
            summary | {"user_id": "u2", "version": 5},
        ],
        "after it, flagged, an older version under the other name live": [
            summary | {"namespace": "n~derived", "version": 5},
        ],
        "after it, the key written again later still": [summary | {"version": 15}],
        "after it, a value live that the delete did not check": [summary | {"version": 7}],
    }.get(case, [])
    ch = RecordingCH().on("FROM loom.memory FINAL ARRAY JOIN", [row])
    ch.on(restore_carry._LIVE_SOURCES[:80], [r | {"memory_key": "k1"} for r in live])
    tags = ["consolidated", "src:k1", "src:k2", "stale-source:k1"]
    ch.on("AND has(tags, 'consolidated') AND has(tags, {srctag:String})", [
        summary | {"org": "o", "memory_key": "s", "tags": tags}
    ])  # fmt: skip
    sources = [{"memory_key": "k2"}] if "another source of it live" in case else []
    ch.on("SELECT DISTINCT memory_key FROM loom.memory FINAL", sources)
    gone = {"removed since": [{"memory_key": "k2", "last": 13}]}
    gone["removed before"] = [{"memory_key": "k2", "last": 11}]
    ch.on(
        "SELECT memory_key, max(version) AS last FROM loom.memory FINAL",
        next((rows for when, rows in gone.items() if case.endswith(when)), []),
    )
    copy = _Copy(monkeypatch, _copy(ch))
    asked: list[dict[str, Any]] = []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        return {k: _head(12) for k in keys}

    async def skipper(*_: Any, **__: Any) -> Any:
        return lambda _head: "a person" in case

    monkeypatch.setattr(lifecycle, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(lifecycle.protection_gate, "skipper", skipper)

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        asked.append(kwargs)
        return len(kwargs["unjudged"])

    async def refused_heads(keys: Any, *, ch: Any) -> dict[Any, int]:
        return dict.fromkeys(keys, 3) if "quoting" in case else {}

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    monkeypatch.setattr(memory_repo, "refused_heads", refused_heads)
    again = max(
        (int(r["version"]) for r in live if r == summary | {"version": r["version"]}), default=0
    )
    copy.heads = {"k1": _head(again) if again else _head(10, tombstoned=True, source_trace="")}
    copy.heads["s"] = _head(int(row["version"]))
    entry = _delete(AFTER, "k1", 10)
    if case == "before an old delete":
        entry = _delete(POINT - timedelta(days=2), "k1", 10)
    elif case == "before a clear":
        entry |= {"removed_types": []}
    elif case.endswith("does not prove"):
        entry |= {"unproven": True}
    elif case.endswith("did not check"):
        entry |= {"checked": 5}
    for apply in (False, True):
        asked.clear()
        rc = _run(_record(tmp_path, entry), apply=apply, ch=copy.ch)
        captured = capsys.readouterr()
        quoting = apply and "quoting" in case
        assert rc == (3 if left or quoting else 0), captured.out
        quoted = "  summary o/n s v3: left: it quotes a value a delete refused,"
        assert (quoted in captured.out) is quoting, captured.out
        found = [k["unjudged"] for k in asked if k["unjudged"]]
        assert found == ([{("o", *list(summary.values()), "s")}] if judged else [])
        status = restore_carry.ISSUED if apply else restore_carry.WOULD
        assert (f": {status}, {restore_carry._DELETED_ROWS}\n" in captured.out) is judged
        named = "  summary o/n s v12: left: written after the store's tombstone of its source k1,"
        assert (named in captured.out) is left, captured.out
        assert ("1 summaries of deleted keys are left" in captured.err) is (left or quoting)


@pytest.mark.parametrize("fails", [False, True], ids=["carried", "another entry fails"])
@pytest.mark.parametrize(
    ("case", "named"),
    [
        ("a delete since the point", True),
        ("a delete since the point, which fails", False),
        ("an old delete", False),
        ("an old delete whose derived rows alone this run retires", False),
        ("an old delete this run carries", True),
        ("a summary written while the delete ran", True),
        ("a delete of a kept version beside another", False),
        ("a clear", False),
        ("a summary written since", False),
        ("a flagged one", False),
        ("a redacted one", False),
        ("a deleted one", False),
        ("one that quotes no refused value", False),
    ],
)
def test_an_apply_names_the_summaries_it_judged_and_could_not_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    named: bool,
    fails: bool,
) -> None:
    """A summary of k1 at v3 is live and unflagged when the apply ends: one that quotes a
    refused value is named, with exit 3, where a delete of k1 at v10 judged it here. A
    delete from before the backup's window judged it before the backup, unless this run
    tombstones a head the copy still holds live, which judges one of any version; a delete
    of a kept version beside another live one and a clear judge none. A run another entry
    of which fails names it all the same: a run again may not."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    who = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    again = case == "a summary written since"
    while_ran = case.endswith("while the delete ran")
    row = who | {"memory_key": "s", "version": 20 if again else 12 if while_ran else 3}
    row |= {"source": "src:k1", "gone": int("deleted" in case)}
    row |= {"redacted": int("redacted" in case), "flagged": int("flagged" in case)}
    beside = "kept version" in case
    ch = RecordingCH().on("FROM loom.memory FINAL ARRAY JOIN", [row])
    other = who | {"user_id": "u2", "memory_key": "k1", "version": 4}
    written = who | {"memory_key": "k1", "version": 15}
    ch.on(restore_carry._LIVE_SOURCES[:80], [other] * beside + [written] * again)
    if "derived rows alone" in case:
        lowest = who | {"memory_key": "k1", "lowest": 3}
        ch.on("AS lowest FROM loom.memory_embeddings", [lowest])
    copy = _Copy(monkeypatch, _copy(ch))

    async def retire_headless(key: Any, types: Any, **_: Any) -> int:
        retired.append(key)
        if case.endswith("which fails"):
            raise TimeoutError
        return 1

    carry = handlers.carry_tombstone

    async def carry_tombstone(head: Any, **kwargs: Any) -> Any:
        if head.version == 2:  # the other entry's
            raise TimeoutError
        return await carry(head, **kwargs)

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    retired: list[Any] = []

    async def refused_heads(keys: Any, *, ch: Any) -> dict[Any, int]:
        return {} if "no refused" in case else dict.fromkeys(keys, int(row["version"]))

    async def no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(memory_repo, "live_rows_for_keys", no_rows)
    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    monkeypatch.setattr(memory_repo, "refused_heads", refused_heads)
    copy.heads = {"k1": _head(10, tombstoned=True), "s": _head(int(row["version"]))}
    old = case.startswith("an old delete")
    entry = _delete(POINT - timedelta(days=2) if old else AFTER, "k1", 10)
    if case.endswith("this run carries") or while_ran:
        copy.heads["k1"] = _head(1)
    elif again:
        copy.heads["k1"] = _head(15)
    elif beside:
        entry |= {"label": {"input_namespaces": ["user:u1#kept"]}}
    elif case == "a clear":
        entry |= {"removed_types": []}
    others = [_delete(AFTER, "k9", 11)] * fails
    copy.heads["k9"] = _head(2)
    rc = _run(_record(tmp_path, entry, *others), apply=True, ch=copy.ch)
    out = capsys.readouterr().out
    assert (f"s v{row['version']}: left: it quotes a value a delete refused," in out) is named, out
    assert retired or "derived rows alone" not in case
    failed = fails or case.endswith("which fails")
    assert rc == (1 if failed else restore_carry.UNCARRIED_EXIT if named else 0), out


@pytest.mark.parametrize(
    ("case", "previewed", "left"),
    [
        ("no other entry", True, True),
        ("a later delete of its other source", False, False),
        ("a later delete of its other source, of a kept version", False, False),
        ("another user's later delete of the key", False, False),
        ("a later delete of the key, under a later head", False, False),
        ("its own delete", False, False),
        ("a clear of its other source", True, True),
        ("a write of another entry", True, False),
    ],
)
def test_a_summary_another_entry_takes_is_not_named_as_left(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    previewed: bool,
    left: bool,
) -> None:
    """A delete of k1 at v10 leaves a summary of k1 and k2 at v15 in doubt. The run names it
    once every entry has run, when none judged it, deleted it or wrote it again. A clear
    judges no summary. The dry run writes nothing, so it also names one that an entry's own
    write would change."""
    from server.memory.app import handlers

    who = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    sources = ["src:k1", "src:k2"]
    row = who | {"memory_key": "s", "version": 15, "gone": 0, "redacted": 0, "flagged": 0}
    ch = RecordingCH().on(
        "FROM loom.memory FINAL ARRAY JOIN", [row | {"source": source} for source in sources]
    )
    later = "later head" in case
    ch.on(
        restore_carry._LIVE_SOURCES[:80], [who | {"memory_key": "k1", "version": 30}] * int(later)
    )
    copy = _Copy(monkeypatch, _copy(ch))
    gone = _head(10, tombstoned=True)
    written = case == "a write of another entry"

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        if kwargs["apply"] and kwargs["unjudged"]:
            copy.heads["s"] = gone
        return len(kwargs["unjudged"])

    async def carry_tombstone(head: Any, **_: Any) -> int:
        copy.heads["s"] = _head(16) if written else gone
        return 99

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    other = _delete(AFTER + timedelta(seconds=1), "k2", 20)
    if case.startswith("another user's"):
        other |= {"memory_key": "k1", "user_id": "u2"}
    elif later:
        other |= {"memory_key": "k1"}
    elif case == "its own delete" or written:
        other |= {"memory_key": "k3" if written else "s"}
    elif case.startswith("a clear"):
        other |= {"removed_types": []}
    if "kept version" in case:
        other |= {"label": {"input_namespaces": ["user:u1#kept"]}}
    record = _record(tmp_path, _delete(AFTER, "k1", 10), *[other] * (case != "no other entry"))
    for apply in (False, True):
        copy.heads = {"k1": _head(30) if later else gone, "k2": gone, "s": _head(15)}
        copy.heads["k3"] = _head(1)
        rc = _run(record, apply=apply, ch=copy.ch)
        out = capsys.readouterr().out
        named = left if apply else previewed
        assert ("  summary o/n s v15: left: " in out) is named, out
        assert rc == (restore_carry.UNCARRIED_EXIT if named else 0), out


def test_the_deletes_run_in_the_order_the_store_ran_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file holds the deletes of three reads, each in an order of its own. A delete
    judges the summaries of its key by the sources that live then, so the apply runs them
    by time, and by version within a second."""
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {k: _head(1) for k in ("k1", "k2", "k3")}
    later = AFTER + timedelta(minutes=5)
    path = _record(
        tmp_path,
        _delete(later, "k3", 30),
        _delete(later, "k2", 20),
        _delete(AFTER, "k1", 10),
    )
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert re.findall(r" m-(k\d) v", out) == ["k1", "k2", "k3"], out


@pytest.mark.parametrize(
    ("held", "taken"),
    [
        ([], True),
        ([{"memory_key": "k2", "version": 5}], False),
        ([{"memory_key": "k2", "version": 5, "gone": True}], True),
        ([{"memory_key": "k2", "version": 15, "gone": True}], False),
        ([{"memory_key": "k1", "version": 15}], True),
        ([{"memory_key": "k1", "version": 15, "namespace": "n~derived"}], True),
        ([{"memory_key": "k1", "version": 5, "namespace": "n~derived"}], False),
        ([{"memory_key": "k1", "version": 5, "user_id": "u2"}], False),
        ([{"memory_key": "k1", "version": 5, "user_id": "u2", "gone": True}], True),
        ([{"memory_key": "k1", "version": 15, "user_id": "u2", "gone": True}], False),
    ],
)
def test_a_delete_would_have_taken_a_summary_no_other_source_of_which_lived(
    monkeypatch: pytest.MonkeyPatch, held: list[dict[str, Any]], taken: bool
) -> None:
    """What a delete of k1 at v10 would have done to a live summary of k1 and k2 at v12:
    flagged it for another source that is live, or that went after v12. Another user's
    value of k1 is a source of it, and so is an older version at the deleted value's identity
    under the namespace's other name. A later write at that identity is none, under either."""
    import server.memory.store as memory_repo
    from server.memory.store import protection_gate
    from tests.unit import clickhouse_local

    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("no clickhouse binary on PATH")
    base = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    base |= {"memory_type": "semantic", "value": '"v"'}
    at = {"tombstoned_at": "2026-01-01 00:00:00"}
    tags = ["consolidated", "src:k1", "src:k2", "stale-source:k1"]
    rows = [base | {"memory_key": "s", "version": 12, "tags": tags}]
    rows += [
        base | {k: v for k, v in r.items() if k != "gone"} | (at if r.get("gone") else {})
        for r in [{"memory_key": "k1", "version": 10, "gone": True}, *held]
    ]
    setup = [clickhouse_local.ddl("memory"), *(_insert("memory", json.dumps(r)) for r in rows)]

    class Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            return clickhouse_local.run(setup, sql, params)

    async def unprotected(*_: Any, **__: Any) -> frozenset[Any]:
        return frozenset()

    monkeypatch.setattr(protection_gate, "of", unprotected)
    removed = ("o", "n", "a", "u1", "-", "k1")
    summary = (*removed[:5], "s")
    got = asyncio.run(memory_repo.deleted_with_source(removed, 10, {summary: 12}, ch=Local()))
    assert got == ({summary} if taken else set())


def test_the_summaries_of_a_key_are_read_with_the_mark_of_a_delete_of_a_source() -> None:
    """A summary a delete of one source flagged is read as flagged under each source it
    names, and as unflagged once a person has made it active again, its tag kept; a
    tombstoned one is gone, a redacted one is read as such, and one whose head names the
    source no longer is not read."""
    from tests.unit import clickhouse_local

    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("no clickhouse binary on PATH")
    base = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    base |= {"memory_type": "semantic", "value": '"v"'}
    both, flag = ["consolidated", "src:k1", "src:k2"], {"status": "conflicted"}
    rows = [
        base | {"memory_key": "s", "version": 3, "tags": both},
        base | {"memory_key": "s", "version": 4, "tags": [*both, "stale-source:k1"]} | flag,
        base | {"memory_key": "kept", "version": 7, "tags": [*both[:2], "stale-source:k1"]},
        base | {"memory_key": "disputed", "version": 8, "tags": both[:2]} | flag,
        base
        | {"memory_key": "gone", "version": 5, "tags": both[:2]}
        | {"tombstoned_at": "2026-01-01 00:00:00"},
        base | {"memory_key": "rebuilt", "version": 3, "tags": both[:2]},
        base | {"memory_key": "rebuilt", "version": 6, "tags": ["consolidated", "src:k3"]},
        base | {"memory_key": "plain", "version": 3, "tags": ["src:k1"]},
        base
        | {"memory_key": "scrubbed", "version": 3, "tags": both[:2]}
        | {"redacted_at": "2026-01-01 00:00:00"},
    ]
    setup = [clickhouse_local.ddl("memory"), *(_insert("memory", json.dumps(r)) for r in rows)]
    keys = [("n", "src:k1"), ("n", "src:k2")]
    params = {"org": "o", "namespaces": ["n"], "keys": keys}
    got = clickhouse_local.run(setup, restore_carry._SUMMARIES, params)
    assert sorted(
        (r["memory_key"], int(r["version"]), r["source"])
        + tuple(int(r[c]) for c in ("gone", "redacted", "flagged"))
        for r in got
    ) == [
        ("disputed", 8, "src:k1", 0, 0, 0),
        ("gone", 5, "src:k1", 1, 0, 0),
        ("kept", 7, "src:k1", 0, 0, 0),
        ("s", 4, "src:k1", 0, 0, 1),
        ("s", 4, "src:k2", 0, 0, 1),
        ("scrubbed", 3, "src:k1", 0, 1, 0),
    ]


def test_an_earlier_apply_s_tombstone_under_the_other_name_is_finished(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record proves a memory.delete of the key under the shadow at v100 and a later
    one under the namespace at v300, the shadow written again at v200 in between. An
    earlier apply tombstoned the shadow's v200 for the later delete and stopped: the next
    finishes it, though the record also proves a delete of the shadow's key, which is
    earlier and removed no version that late."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    trace = f"restore-carry:{_iso(NOW)}@300/200/semantic:300:{DELETED_AT}/:{DELETED_AT}"
    shadow = _head(201, tombstoned=True, source_trace=trace)
    finished: list[Any] = []

    async def retire_tombstoned(head: Any, **kwargs: Any) -> None:
        finished.append(head)

    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    copy.heads, copy.shadowed = {"k1": _head(1)}, {"k1": shadow}
    earlier = _delete(AFTER, "k1", 100) | {"namespace": "n~derived"}
    path = _record(tmp_path, earlier, _delete(AFTER, "k1", 300))
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert finished == [shadow], out
    assert copy.names() == ["memory.delete"], out  # the namespace's head, tombstoned


@pytest.mark.parametrize("own", ["no row", "an older head", "a later head"])
def test_each_key_an_apply_tombstones_gets_its_audit_row_whatever_the_other_name_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, own: str
) -> None:
    """The copy serves the key's version under the other name, which the store's delete
    removed with its own: the apply tombstones it and writes its `memory.delete` row, under
    the name it is stored under, also where the key's own name holds no row or a later
    write's. Fails when only the entry's own key gets a row."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    written: list[Any] = []

    async def carry_tombstone(head: Any, **_: Any) -> None:
        assert len(copy.audits) == len(written)  # each row once its carry is done
        written.append(head)

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    heads = {"an older head": _head(1), "a later head": _head(50)}
    copy.heads, copy.shadowed = {"k1": heads[own]} if own in heads else {}, {"k1": _head(5)}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _unserved(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 0
    both = ["n~derived", "n"] if own == "an older head" else ["n~derived"]
    assert [(op, row["subject"]["namespace"]) for op, row in copy.audits] == [
        ("memory.delete", ns) for ns in both
    ]
    assert all(row["subject"]["restore_carry"] for _, row in copy.audits)


def test_a_carry_under_the_other_name_that_stopped_before_its_audit_row_is_finished_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An earlier apply tombstoned the key's version under the other name and stopped
    before its audit row, and the copy holds no row under the key's own name, so no row of
    the entry ever says it is done: the next apply retires the rows and writes that row,
    and one after it does neither."""
    from server.memory.app import handlers

    carried: list[dict[str, str]] = []
    copy = _Copy(monkeypatch, _carry_log(carried))
    finished: list[Any] = []

    async def retire_tombstoned(head: Any, **_: Any) -> None:
        finished.append(head)

    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    trace = f"restore-carry:{_iso(NOW)}@10/5/semantic:10:{DELETED_AT}/:{DELETED_AT}"
    shadow = _head(11, tombstoned=True, source_trace=trace)
    copy.shadowed = {"k1": shadow}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _unserved(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert finished == [shadow]
    ((op, row),) = copy.audits
    assert (op, row["subject"]["namespace"]) == ("memory.delete", "n~derived")
    who = {"namespace": "n~derived", "agent": "a", "user_id": "u1", "session_id": "-"}
    carried.append({"event_type": "memory.delete", "memory_key": "k1", **who})
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert finished == [shadow] and len(copy.audits) == 1


@pytest.mark.parametrize("gone", [None, 5])
def test_a_version_the_store_s_delete_kept_under_the_other_name_stays(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    gone: int | None,
) -> None:
    """The store's memory.delete left the key's version under the other name, one a person
    protects that its caller may not remove, so the record holds no tombstone of it, or an
    earlier version's alone: the copy's live head there stays, and only the key's own goes."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    main, shadow = _head(1), _head(5)
    written: list[Any] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> None:
        written.append(head)

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads, copy.shadowed = {"k1": main}, {"k1": shadow}
    earlier = [] if gone is None else [_unserved(AFTER, version=gone)]
    path = _record(tmp_path, _delete(AFTER, "k1", 10), *earlier)
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert written == [main], out
    assert f"v10 at {_iso(AFTER)}: issued\n" in out


_NAMED_AGAIN = "not carried: a delete removed this version without serving it to its caller"


@pytest.mark.parametrize("apply", [True, False])
@pytest.mark.parametrize(
    ("head", "status"),
    [
        (_head(5), _NAMED_AGAIN),
        (_head(15), "skipped: the copy holds a later version"),
        (_head(9, tombstoned=True), "skipped: deleted in the copy"),
        (None, "skipped: the copy does not hold the key"),
    ],
    ids=["served again", "a later head", "deleted", "no row"],
)
def test_a_version_a_delete_did_not_serve_its_caller_is_named_when_the_copy_serves_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: Any,
    status: str,
    apply: bool,
) -> None:
    """A delete tombstones the versions of its key its caller is not served with no refusal
    and no call that names them. One the copy serves again is named, by its line of the
    record, for the operator to delete again, and the run exits 3: no row tells which
    summaries went with it. Nothing is written."""
    copy = _Copy(monkeypatch, _copy())
    copy.shadowed = {} if head is None else {"k1": head}
    path = _record(tmp_path, _unserved(AFTER))
    named = status == _NAMED_AGAIN
    assert _run(path, apply=apply, ch=copy.ch) == (3 if named else 0)
    out, err = capsys.readouterr()
    (line,) = (x for x in out.splitlines() if "m-k1 v9 " in x)
    assert f"o/n~derived m-k1 v9 at {_iso(AFTER)}: {status}" in line
    assert ("delete the key line 2 of the record names" in line) is named
    assert ("1 keys are left that a delete removed without serving" in err) is named
    assert copy.names() == []


def test_a_key_an_earlier_line_leaves_is_named_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A delete the record does not prove leaves the key and names its line: the version a
    later delete did not serve its caller adds no second advice for the same key."""
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(5)}
    unproven = _delete(AFTER, "k1", 10) | {"unproven": True}
    path = _record(tmp_path, unproven, _unserved(AFTER, version=12, namespace="n"))
    assert _run(path, apply=True, ch=copy.ch) == 3
    out, err = capsys.readouterr()
    assert "v12 at " + _iso(AFTER) + ": not carried: an earlier line names the key\n" in out
    assert "without serving" not in err


@pytest.mark.parametrize("held", ["no row", "the store's tombstone", "a later head"])
@pytest.mark.parametrize("apply", [True, False])
def test_the_search_rows_of_a_version_a_delete_did_not_serve_are_retired(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    held: str,
    apply: bool,
) -> None:
    """Search serves a live search row whose key has no live head. A backup that copied the
    search rows before the delete and the heads after, or the heads before the write, holds
    such a row: it goes, with the version's chunks, within the tombstone's version and time,
    under a removal of the version's id. A later head keeps its own rows, and the key's
    runs and summaries stay."""
    from server.core import governance_journal
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _other_name_search_rows())
    retired: list[tuple[Any, ...]] = []
    bodies: list[Any] = []
    removal = governance_journal.removal

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        retired.append((key, types, kwargs))
        return 2

    def recorded(path: str, **kwargs: Any) -> Any:
        bodies.append((path, kwargs["namespace"], kwargs["body"]))
        return removal(path, **kwargs)

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    monkeypatch.setattr(governance_journal, "removal", recorded)
    heads = {
        "no row": (None, restore_carry._DERIVED_ROWS),
        "the store's tombstone": (_head(9, tombstoned=True), restore_carry._DELETED_ROWS),
        "a later head": (_head(15), restore_carry._REMOVED_ROWS),
    }
    head, rows = heads[held]
    copy.shadowed = {} if head is None else {"k1": head}
    path = _record(tmp_path, _unserved(AFTER))
    assert _run(path, apply=apply, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v9 at {_iso(AFTER)}: {'issued' if apply else 'would issue'}, {rows}\n" in out
    ((key, types, kwargs),) = retired
    assert (key, types) == (("o", "n~derived", "a", "u1", "-", "k1"), {})
    assert kwargs == {
        "version": 9,
        "before": AFTER.replace(tzinfo=None),
        "checked": False,
        "apply": apply,
        "head": head if held == "a later head" else None,
        "summaries": False,
        "cleared": False,
    }
    assert bodies == ([("memory.delete", "n~derived", {"ids": ["m-k1"]})] if apply else [])


@pytest.mark.parametrize("other", ["none", "deleted", "served"])
def test_the_record_of_a_kind_a_delete_did_not_serve_goes_unless_the_other_name_serves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, other: str
) -> None:
    """A kind's record is under the target whichever name its row is stored under: the
    delete closed it with the version, unless its writer's row under the other name stayed.
    Where the copy serves that row, the record is that row's, and the carry leaves it."""
    from server.memory.app import handlers
    from server.memory.domain.delete_marks import Removed

    copy = _Copy(monkeypatch, _other_name_search_rows())
    asked: list[Any] = []

    async def retire_headless(key: Any, types: Any, **_: Any) -> int:
        asked.append(types)
        return 1

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    copy.heads = {} if other == "none" else {"k1": _head(5, tombstoned=other == "deleted")}
    path = _record(tmp_path, _unserved(AFTER) | {"memory_type": "decision"})
    assert _run(path, apply=True, ch=copy.ch) == 0
    gone = {"decision": Removed(9, AFTER.replace(tzinfo=None))}
    assert asked == [{} if other == "served" else gone]


@pytest.mark.parametrize("apply", [True, False])
@pytest.mark.parametrize(
    "case",
    [
        "rows of both values",
        "rows of the first alone",
        "the first value served",
        "the first delete's, under the other name",
        "a later head",
    ],
)
def test_the_rows_of_a_value_written_after_a_proven_delete_go_with_the_later_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    apply: bool,
) -> None:
    """The record proves a delete of the key at v10, and a later delete served its caller
    no version of it at v30: a value was written in between. The delete step retires what
    was made by its own time alone, so the later delete's line retires the chunks of the
    second value, which search serves without a head. The dry run names on each line what
    the apply does: the second counts none the first takes. Fails when the key's second
    line is skipped because the first tombstoned it, or when the dry run counts the first
    value's rows twice."""
    from server.memory.app import handlers

    ch = RecordingCH()
    row = {"agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1", "lowest": 5}
    row["namespace"] = "n~derived"
    ch.on("AS lowest FROM loom.memory_embeddings", [row])
    copy = _Copy(monkeypatch, _copy(ch))
    later = AFTER + timedelta(minutes=5)
    first, second = (AFTER - timedelta(seconds=5)), (later - timedelta(seconds=5))
    alone = case == "rows of the first alone"
    chunks = [t.replace(tzinfo=None) for t in ((first,) if alone else (first, second))]

    async def retire_headless(key: Any, types: Any, **kwargs: Any) -> int:
        if key[1] != "n~derived":
            return 0
        gone = [made for made in chunks if made <= kwargs["before"]]
        if kwargs["apply"]:
            chunks[:] = [made for made in chunks if made not in gone]
        return len(gone)

    async def carry_tombstone(head: Any, **kwargs: Any) -> None:
        chunks[:] = [made for made in chunks if made > kwargs["before"]]
        copy.shadowed = {"k1": _head(40, tombstoned=True)}

    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    heads = {"the first value served": _head(5), "a later head": _head(50)}
    copy.shadowed = {"k1": heads[case]} if case in heads else {}
    namespace = "n" if case.endswith("other name") else "n~derived"
    proven = _delete(AFTER, "k1", 10) | {"namespace": namespace}
    path = _record(tmp_path, proven, _unserved(later, version=30))
    assert _run(path, apply=apply, ch=copy.ch) == 0
    out = capsys.readouterr().out
    status = restore_carry.ISSUED if apply else restore_carry.WOULD
    (own,) = (x for x in out.splitlines() if "m-k1 v10 " in x)
    (line,) = (x for x in out.splitlines() if "m-k1 v30 " in x)
    assert f": {status}" in own, out
    if alone:
        assert ": skipped: " in line, out
    else:
        assert f": {status}, only the rows derived from " in line, line
    assert len(chunks) == (0 if apply else 1 if alone else 2)


def test_a_delete_a_later_version_undid_is_not_exported() -> None:
    """On clickhouse-local, against the table as schema.sql has it. A delete that served
    its caller no version records no refusal, so a `memory.restore` or a write of the same
    text brings the version back: its tombstone is passed over, whatever text the key took
    after, and an earlier one of another text stands. A write of another text undoes none,
    nor does an older version of the text, and rows with no hash are told by their value."""
    from tests.unit import clickhouse_local

    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("no clickhouse binary on PATH")
    base = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    base |= {"memory_type": "decision"}

    def version(key: str, v: int, text: str, trace: str | None = None, **row: Any) -> str:
        held = {"memory_id": _M, "memory_key": key, "version": v, "source_trace": trace or ""}
        held |= {"value": json.dumps(text), "content_sha256": f"{ord(text):064x}"}
        gone = {} if trace is None else {"tombstoned_at": "2026-01-02 00:00:00"}
        return _insert("memory_versions", json.dumps(base | held | gone | row))

    mark = "deleted:label"
    rows = [
        *(version("deleted", 1, "x"), version("deleted", 2, "x", mark)),
        *(version("restored", 1, "x"), version("restored", 2, "x", mark)),
        *(
            version("restored", 3, "x"),
            version("changed", 1, "x"),
            version("changed", 2, "x", mark),
        ),
        *(version("changed", 3, "x"), version("changed", 4, "y")),
        *(version("other text", 2, "x", mark), version("other text", 3, "y")),
        *(version("expired since", 2, "x", mark), version("expired since", 3, "x", "")),
        *(version("first stands", 2, "x", mark), version("first stands", 4, "y", mark)),
        version("first stands", 5, "y"),
        *(version("twice", 2, "x", mark), version("twice", 3, "x"), version("twice", 4, "x", mark)),
        version("unhashed", 2, "x", mark, content_sha256=""),
        version("unhashed", 3, "x", content_sha256=""),
        version("unhashed other", 2, "x", mark, content_sha256=""),
        version("unhashed other", 3, "y", content_sha256=""),
        version("another delete's", 2, "x", "conversation:t1"),
        version("another org's", 2, "x", mark, org="p"),
    ]
    setup = [clickhouse_local.ddl("memory_versions"), *rows]
    got = clickhouse_local.run(
        setup, restore_carry._UNSERVED_DELETES, {"org": "o", "unserved": mark}
    )
    assert {r["memory_key"]: int(r["version"]) for r in got} == {
        "deleted": 2,
        "other text": 2,
        "expired since": 2,
        "first stands": 2,
        "twice": 4,
        "unhashed other": 2,
    }
    assert {(r["memory_id"], r["memory_type"], r["namespace"]) for r in got} == {
        (_M, "decision", "n")
    }


def test_a_failed_tombstone_under_the_other_name_fails_that_key_s_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other-name carry's tombstone of the shadow's v7, by the namespace key's delete at
    v10, fails after the shadow key's own delete at v5 ran: the later entry of the shadow
    key, whose head may have moved since the batch's read, fails too, and the next run
    carries both."""
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    main, shadow = _head(1), _head(7)

    async def carry_tombstone(head: Any, **kwargs: Any) -> None:
        if head is shadow:
            raise RuntimeError("stopped before the tombstone")

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    copy.heads, copy.shadowed = {"k1": main}, {"k1": shadow}
    own = _delete(AFTER, "k1", 5) | {"namespace": "n~derived"}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), own, _unserved(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 1
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if "unserved_delete o/n~derived m-k1 v9 " in x)
    assert line.endswith("failed: an earlier entry of the key failed; run again"), out


def test_a_sweep_is_audited_once_every_tombstone_of_it_this_run_wrote_stands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sweep's row says each of its tombstones finished: a failure after one tombstone
    leaves the row out, and the next apply finishes both and writes it."""
    from server.memory.app import handlers

    carried: list[dict[str, str]] = []
    copy = _Copy(monkeypatch, _carry_log(carried))
    written: list[str] = []

    async def carry_tombstone(head: Any, **kwargs: Any) -> int:
        written.append(head.key)
        if head.key == "k2":
            raise RuntimeError("stopped after the tombstone")
        return 11

    retired: list[str] = []

    async def retire_tombstoned(tombstone: Any, **_: Any) -> None:
        retired.append(tombstone.key)

    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    copy.heads = {k: SimpleNamespace(**vars(_head(1)), key=k) for k in ("k1", "k2")}
    swept = [_delete(AFTER, k) | {"swept": "blacklist.sweep:p-1"} for k in ("k1", "k2")]
    path = _record(tmp_path, *swept)
    assert _run(path, apply=True, ch=copy.ch) == 1
    assert written == ["k1", "k2"] and copy.audits == []
    capsys.readouterr()
    # Both tombstones are in, the apply's, and no sweep row says they finished.
    marked = vars(
        _head(11, tombstoned=True, source_trace=SWEPT, expire_reason="blacklist.sweep:p-1")
    )
    copy.heads = {k: SimpleNamespace(**marked, key=k) for k in ("k1", "k2")}
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert retired == ["k1", "k2"] and written == ["k1", "k2"]
    assert capsys.readouterr().out.count(": issued: finished an earlier apply's tombstone") == 2
    ((op, audit),) = copy.audits
    assert op == "blacklist.sweep" and audit["subject"]["pattern_id"] == "p-1"
    # The sweep's row is in: a third apply leaves both.
    carried.append({"event_type": "blacklist.sweep", "namespace": "n", "pattern_id": "p-1"})
    retired.clear()
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert retired == [] and len(copy.audits) == 1


def test_a_sweep_that_reached_a_namespace_s_derived_shadow_has_one_audit_row_of_the_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`blacklist.sweep` names the target and sweeps its shadow with it: an apply files the
    sweep's row there once, for the tombstones under either name, where `audit.list` of
    the namespace reads it, and one that failed under the shadow leaves it for the apply
    that finishes it, whose own row a later one finds."""
    from server.core import naming
    from server.memory.app import handlers

    carried: list[dict[str, str]] = []
    copy = _Copy(monkeypatch, _carry_log(carried))
    failing = [True]

    async def carry_tombstone(head: Any, **_: Any) -> int:
        if head.where == "shadow" and failing:
            raise RuntimeError("refused")
        return 11

    async def retire_tombstoned(tombstone: Any, **_: Any) -> None:
        finished.append(tombstone.where)

    finished: list[str] = []
    monkeypatch.setattr(handlers, "carry_tombstone", carry_tombstone)
    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    copy.heads = {"k1": SimpleNamespace(**vars(_head(1)), where="target")}
    copy.shadowed = {"k2": SimpleNamespace(**vars(_head(1)), where="shadow")}
    sweep = {"swept": "blacklist.sweep:p-1"}
    path = _record(
        tmp_path,
        _delete(AFTER, "k1") | sweep,
        _delete(AFTER, "k2") | sweep | {"namespace": naming.shadow_of("n")},
    )
    assert _run(path, apply=True, ch=copy.ch) == 1
    assert copy.audits == []
    failing.clear()
    marked = vars(
        _head(11, tombstoned=True, source_trace=SWEPT, expire_reason="blacklist.sweep:p-1")
    )
    copy.heads = {"k1": SimpleNamespace(**marked, where="target")}
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert finished == ["target"]
    ((op, audit),) = copy.audits
    assert op == "blacklist.sweep" and audit["namespace"] == "n"
    assert audit["subject"]["namespace"] == "n" and audit["subject"]["pattern_id"] == "p-1"
    # The row is in: a later apply leaves the tombstones under both names.
    carried.append({"event_type": "blacklist.sweep", "namespace": "n", "pattern_id": "p-1"})
    copy.shadowed = {"k2": SimpleNamespace(**marked, where="shadow")}
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert finished == ["target"] and len(copy.audits) == 1


def test_a_key_the_record_holds_a_sweep_and_a_delete_of_is_finished_by_its_own_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The apply's tombstone of a delete is not a sweep's, nor the other way round: a
    later apply finishes it for the entry that wrote it and reads that entry's row."""
    from server.memory.app import handlers

    carried: list[dict[str, str]] = []
    copy = _Copy(monkeypatch, _carry_log(carried))
    retired: list[Any] = []

    async def retire_tombstoned(tombstone: Any, **_: Any) -> None:
        retired.append(tombstone)

    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    sweep = _delete(BEFORE, "k1", 5) | {"swept": "blacklist.sweep:p-1"}
    path = _record(tmp_path, sweep, _delete(AFTER, "k1", 10))
    copy.heads = {"k1": _head(11, tombstoned=True, source_trace=TRACE)}
    carried.append(
        {"event_type": "memory.delete", "namespace": "n", "agent": "a", "user_id": "u1"}
        | {"session_id": "-", "memory_key": "k1"}
    )
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert not retired and copy.audits == []
    assert ": issued" not in capsys.readouterr().out
    # The sweep's tombstone of the key, and a delete entry of it: the sweep's row decides.
    carried.clear()
    copy.heads = {
        "k1": _head(11, tombstoned=True, source_trace=TRACE, expire_reason="blacklist.sweep:p-1")
    }
    carried.append({"event_type": "blacklist.sweep", "namespace": "n", "pattern_id": "p-1"})
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert not retired and copy.audits == []


def test_a_tombstone_the_apply_wrote_for_a_key_s_other_entry_is_finished_by_that_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record holds a sweep of k1 and a later delete of it. An earlier apply wrote
    the delete's tombstone and stopped before the rows derived from the value, one of
    which the copy still holds live. The sweep's entry does not take that tombstone for
    the store's, whose derived rows it would retire: it leaves it, and the delete's entry
    finishes it and writes its row, in the dry run as in the apply."""
    from server.memory.app import handlers

    key = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k1"}
    ch = RecordingCH().on("'blacklist.sweep')", lambda sql, params: [])
    copy = _Copy(
        monkeypatch, _copy(ch.on("AS lowest FROM loom.memory_embeddings", [key | {"lowest": 3}]))
    )
    retired: list[Any] = []

    async def retire_tombstoned(tombstone: Any, **_: Any) -> None:
        retired.append(tombstone)

    async def retire_headless(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("the tombstone is the apply's")

    monkeypatch.setattr(handlers, "retire_tombstoned", retire_tombstoned)
    monkeypatch.setattr(handlers, "retire_headless", retire_headless)
    sweep = _delete(AFTER, "k1", 5) | {"swept": "blacklist.sweep:p-1"}
    path = _record(tmp_path, sweep, _delete(AFTER, "k1", 10))
    tombstone = _head(11, tombstoned=True, source_trace=SWEPT_FIRST)
    copy.heads = {"k1": tombstone}
    for apply in (False, True):
        assert _run(path, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        assert f"v5 at {_iso(AFTER)}: skipped: deleted in the copy\n" in out, out
        finished = "issued: finished" if apply else "would issue: finish"
        assert f"v10 at {_iso(AFTER)}: {finished} an earlier apply's tombstone\n" in out, out
    assert retired == [tombstone]
    ((op, audit),) = copy.audits
    assert op == "memory.delete" and audit["subject"]["memory_key"] == "k1"


def test_a_sweep_whose_batch_read_failed_gets_no_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sweep's row says every tombstone of it finished: one in a batch whose read
    failed did not."""
    import server.memory.store as memory_repo

    copy = _Copy(monkeypatch, _copy())
    reads: list[int] = []

    async def heads(keys: list[tuple[str, ...]], **_: Any) -> dict[tuple[str, ...], Any]:
        reads.append(len(keys))
        if len(reads) == 2:
            raise RuntimeError("the second batch's read failed")
        return {k: _head(1) for k in keys}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    swept = [_delete(AFTER, f"k{n}") | {"swept": "blacklist.sweep:p-1"} for n in range(501)]
    assert _run(_record(tmp_path, *swept), apply=True, ch=copy.ch) == 1
    assert reads == [500, 1]
    assert capsys.readouterr().out.count(": failed: RuntimeError") == 1
    assert copy.names().count("memory.delete") == 500 and copy.audits == []


def test_an_audit_row_that_is_not_written_fails_the_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The row says the carry finished: one that fails fails the entry, for a rerun to
    finish."""
    from server.observability import audit

    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}

    async def emit_strict(op: str, **kwargs: Any) -> str:
        raise RuntimeError("audit row not written")

    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    assert _run(_record(tmp_path, _delete(AFTER, "k1", 10)), apply=True, ch=copy.ch) == 1
    assert ": failed: RuntimeError" in capsys.readouterr().out
    assert copy.names() == ["memory.delete"]


def test_an_erasure_the_copy_holds_unfinished_and_the_record_lacks_is_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A carried delete in its scope waits for it and fails, as every memory write does."""
    copy = _Copy(monkeypatch, _copy())
    carried = _erasure(AFTER)
    copy.open = [
        {"id": carried["id"], "org": "o", "scope_type": "user_id"},
        {"id": "e-open", "org": "o", "scope_type": "namespace"},
    ]
    rc = _run(_record(tmp_path, carried), apply=False, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    out = capsys.readouterr().out
    assert "the copy holds erasure e-open (o namespace, in_progress), which the record" in out
    assert f"erasure {carried['id']} (o user_id, in_progress)" not in out


_SCOPE_OF = "the copy's `loom.erasure_requests` row of the id holds its scope"
_SEND_AGAIN = (
    f"send `erasure.request` for its scope again ({_SCOPE_OF}), and run the apply again "
    "once the ledger's TTL drops it"
)
# What a user's adds, whose request deletes by the spellings the copy's directory ties.
_TIED = (
    ", once the copy's directory ties the user the spellings the store's did, since it "
    f"deletes by those ({restore_carry.SPELLINGS_DOC})"
)


@pytest.mark.parametrize(
    ("row", "named"),
    [
        ({}, f"fails while it runs, and no command runs it again: {_SEND_AGAIN}"),
        ({"status": "failed"}, _SEND_AGAIN),
        # The refusal check leaves an abandoned one out, which fences no write, and
        # `loom erasure-re-verify --resume` may have finished it in the store.
        (
            {"status": "failed", "failure_reason": "max_attempts (5): verify.residue"},
            "does not carry: abandoned, which `loom erasure-re-verify --resume` may have "
            f"finished in the store since: send `erasure.request` for its scope again "
            f"({_SCOPE_OF})\n",
        ),
        ({"scope_type": "user_id"}, f"({_SCOPE_OF}){_TIED}, and run the apply again"),
        (
            {
                "scope_type": "user_id",
                "status": "failed",
                "failure_reason": "max_attempts (5): verify.residue",
            },
            f"for its scope again ({_SCOPE_OF}){_TIED}\n",
        ),
    ],
)
def test_an_unfinished_erasure_of_the_copy_is_named_with_what_finishes_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    row: dict[str, Any],
    named: str,
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.open = [{"id": "e-open", "org": "o", "scope_type": "namespace"} | row]
    rc = _run(_record(tmp_path, _refusal(AFTER)), apply=False, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    assert named in capsys.readouterr().out


def test_an_unfinished_erasure_a_line_names_is_counted_once_and_another_orgs_not_at_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The store's resume of the copy's erasure wrote its refusals again after the point:
    a line of the record names its scope, and the copy's row names it too, one erasure.
    A test that shares its store names the erasures of its own orgs alone."""
    copy = _Copy(monkeypatch, _copy())
    copy.open = [{"id": "e-open", "org": "o", "scope_type": "user_id", "scope_value": "u1"}]
    refusal = _refusal(AFTER) | {"scope_kind": "user_id", "scope_value": "u1"}
    record = _record(tmp_path, refusal)
    assert _run(record, apply=False, ch=copy.ch) == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert "an erasure of the user_id of o at line 2 of" in captured.out
    assert f"send `erasure.request` for it again{_TIED}\n" in captured.out
    assert "the copy holds erasure e-open (o user_id, in_progress)" in captured.out
    assert "1 erasures are not carried" in captured.err
    # A list's refusals name each of its namespaces.
    names = json.dumps({"namespaces": ["n1", "n2"]})
    copy.open = [{"id": "e-list", "org": "o", "scope_type": "namespace_list", "scope_value": names}]
    lines = [_refusal(AFTER) | {"scope_kind": "namespace", "scope_value": n} for n in ("n1", "n2")]
    assert _run(_record(tmp_path, *lines), apply=False, ch=copy.ch) == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert "the copy holds erasure e-list (o namespace_list, in_progress)" in captured.out
    assert "2 erasures are not carried" in captured.err
    copy.open = [{"id": "e-open", "org": "other", "scope_type": "user_id", "scope_value": "u1"}]
    again = tmp_path / "again"
    again.mkdir()
    kwargs = {"backup_end": POINT, "apply": False, "ch": copy.ch, "orgs": {"o", "p"}}
    record = _record(again, _refusal(AFTER))
    assert asyncio.run(restore_carry.apply_record(record, POINT, **kwargs)) == 0
    assert "e-open" not in capsys.readouterr().out


def test_an_unfinished_erasure_the_store_finished_after_the_backup_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The backup copied the ledger after the erasure's refusals and before its
    tombstones, and the store finished it then: requested before the record's window, it
    is not carried, and its refusal is older than the time erasures are run again from,
    so no line names it. The rows of its scope stay in the copy: the apply issues the
    refusal, names the erasure and exits 3."""
    copy = _Copy(monkeypatch, _copy())
    copy.open = [{"id": "e-open", "org": "o", "scope_type": "user_id"}]
    erased = {"scope_kind": "user_id", "scope_value": "u1"}
    refusal = _refusal(POINT - timedelta(minutes=30)) | erased
    rc = _run(_record(tmp_path, refusal), apply=True, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert "the copy holds erasure e-open (o user_id, in_progress)" in captured.out
    assert f"({_SCOPE_OF}){_TIED}, and run the apply again once the ledger's" in captured.out
    assert "1 erasures are not carried" in captured.err


def test_the_export_names_an_erasure_the_store_completed_that_the_ledger_read_leaves_out(
    tmp_path: Path,
) -> None:
    """Requested before the live ledger and completed since: its receipt names it, its
    scope and its latest completion. One the ledger read holds is carried as an erasure."""
    receipt = {"org": "o", "scope_type": "user_id", "scope_value": "u9"}
    late = [
        receipt | {"id": "e-old", "last_at": "2000-01-01 00:00:05"},
        receipt | {"id": "e-1", "last_at": "2000-01-01 00:00:00"},  # the ledger's
        # An apply's rerun after the store's own completion: the latest stands.
        receipt | {"id": "e-band", "last_at": "2000-01-01 00:00:09"},
    ]
    # The ledger's last day holds a completion whose receipt never landed, a speaker's
    # with no scope shown, and e-band's own, earlier, row, whose stored scope names the
    # mirror its receipt shows as `-`.
    late.append(receipt | {"id": "e-band2", "scope_type": "namespace", "scope_value": "-"})
    late[-1] |= {"last_at": "2000-01-01 00:00:09"}
    for r in late:
        r["first_at"] = r["last_at"]
    ledger_late = [
        receipt | {"id": "e-lost", "last_at": "2000-01-01 00:00:02"},
        {"id": "e-sp", "org": "o", "scope_type": "speaker", "scope_value": ""}
        | {"last_at": "2000-01-01 00:00:03"},
        receipt | {"id": "e-band", "last_at": "2000-01-01 00:00:04"},
        {"id": "e-band2", "org": "o", "scope_type": "namespace", "scope_value": "mirror-x"}
        | {"last_at": "2000-01-01 00:00:04"},
    ]
    out = tmp_path / "carry.jsonl"
    store = _store(late=late, ledger_late=ledger_late)
    assert asyncio.run(restore_carry.export(store, out)) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()[1:]]
    named = [
        (e["id"], e["at"][-14:-6], e["scope_value"]) for e in lines if e["kind"] == "late_erasure"
    ]
    assert named == [
        ("e-lost", "00:00:02", "u9"),
        ("e-sp", "00:00:03", ""),
        ("e-old", "00:00:05", "u9"),
        ("e-band", "00:00:09", "u9"),
        ("e-band2", "00:00:09", "mirror-x"),
    ]
    assert lines[-1] == {"kind": "end", "entries": 11}
    # The apply reads the record whole: the kind is one of its own.
    assert restore_carry._checked(out)["format"] == restore_carry.FORMAT


def test_the_export_carries_the_first_completion_of_an_erasure_a_later_run_completed_again(
    tmp_path: Path,
) -> None:
    """The ledger keeps the latest row of a saga, and the recovery worker can complete one
    again that a resume completed first: the scope wrote unfenced from the first
    completion on, which its earliest receipt names, and the apply reads it
    (`_held_since`). One with no earlier receipt names its ledger completion."""
    receipt = {"org": "o", "scope_type": "user_id", "scope_value": "u1", "id": "e-1"}
    late = [receipt | {"first_at": "1999-12-31 23:58:00", "last_at": "2000-01-01 00:00:00"}]
    ledger = [
        {
            "id": "e-2",
            "org": "o",
            "scope_type": "user_id",
            "scope_value": "u2",
            "purge": True,
            "requester": "ops",
            "urgency": "normal",
            "mirror_marked": False,
            "requested_at": "1999-12-31T23:59:00Z",
            "status": "completed",
            "completed_at": "2000-01-01T00:00:00Z",
            "verified_at": None,
        }
    ]
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(_store(late=late, ledger=ledger), out)) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()[1:]]
    firsts = {e["id"]: (e["first_at"], e["at"]) for e in lines if e["kind"] == "erasure"}
    assert firsts == {
        "e-1": ("1999-12-31T23:58:00+00:00", "2000-01-01T00:00:00+00:00"),
        "e-2": ("2000-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00"),
    }
    assert not [e for e in lines if e["kind"] == restore_carry.LATE]


@pytest.mark.parametrize("scope_type", ["namespace", "namespace_list"])
def test_a_namespace_erasure_s_reach_plan_is_carried_into_its_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope_type: str
) -> None:
    """The request of a namespace erasure decides which rows other namespaces hold labelled
    with the erased name it may erase, and its ledger row keeps that plan, which its
    `label_reached.erase` step reads: a run with none erases none of those rows and still
    completes. The record's line carries the plan and nothing else of the row's detail, and
    the apply's row holds it. A saga of an older build made none: its line says so, and its
    run in the copy reaches no other namespace, as in the store."""
    scope = "n" if scope_type == "namespace" else json.dumps({"namespaces": ["n", "n2"]})
    plan = {"m": [0], "m~derived": [7]}
    row = {
        "org": "o",
        "scope_type": scope_type,
        "scope_value": scope,
        "purge": True,
        "requester": "ops",
        "urgency": "normal",
        "mirror_marked": False,
        "requested_at": "1999-12-31T23:59:00Z",
        "status": "completed",
        "completed_at": "2000-01-01T00:00:00Z",
        "verified_at": None,
    }
    details = {
        "e-planned": json.dumps({"label_reach": plan, "label_outside": 3, "copies_reached": []}),
        "e-older": "",
    }
    ledger = [row | {"id": i, "detail": d} for i, d in details.items()]
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(_store(ledger=ledger), out)) == 0
    lines = {e.get("id"): e for e in map(json.loads, out.read_text().splitlines()[1:])}
    assert {i: lines[i]["label_reach"] for i in details} == {"e-planned": plan, "e-older": None}
    assert "label_reach" not in lines["e-1"]  # a user's erasure plans none
    assert "label_outside" not in out.read_text()

    copy = _Copy(monkeypatch, _copy())
    entry = _erasure(POINT + timedelta(minutes=6)) | {"scope_type": scope_type}
    for carried in (plan, "org", None):
        copy.issued.clear()
        named = entry | {"scope_value": scope, "label_reach": carried}
        assert _run(_record(tmp_path, named), apply=True, ch=copy.ch) == 0
        ((name, kwargs),) = copy.issued
        assert name == "erasure"
        held = json.loads(kwargs["row"]["detail"] or "{}")
        assert held == ({} if carried is None else {"label_reach": carried})


def test_a_run_resumed_from_the_copy_s_row_drops_the_notices_it_had_still_to_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The backup holds the row of a running namespace erasure whose notice to a source's
    owner was not sent yet. The store's run sent it since. The apply's run skips the notice
    steps, and its row keeps no notice: the copy's recovery pass sends each pending one of
    a completed erasure."""
    notice = {"source_id": "s", "namespace": "n", "source": "orders", "documents": 1}
    pending = {**notice, "channel": "webhook", "webhook_id": "w", "state": "pending"}
    held = {"owner_notices": [pending], "owner_notices_cut": {"n": 1}, "label_reach": "org"}
    done = _ledger("in_progress", ["memory.tombstone"]) | {"detail": json.dumps(held)}
    ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [done])
    copy = _Copy(monkeypatch, _copy(ch))
    scope = {"scope_type": "namespace", "scope_value": "n", "label_reach": "org"}
    entry = _erasure(POINT + timedelta(minutes=6)) | scope
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    ((_, kwargs),) = copy.issued
    assert {"source_owner.capture", "source_owner.notify"} <= kwargs["previously_completed"]
    assert json.loads(kwargs["row"]["detail"]) == {"label_reach": "org"}


def _late(at: datetime, erasure_id: str = "e-old", **scope: str) -> dict[str, Any]:
    named = {"org": "o", "scope_type": "user_id", "scope_value": "u1"} | scope
    return {"kind": restore_carry.LATE, "at": _iso(at), "id": erasure_id, **named}


def test_an_erasure_the_store_completed_after_the_point_is_named_with_no_ledger_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The copy's ledger row of it left with the ledger's TTL, and its refusal is older than
    the time erasures are run again from: its receipt's line names it, once, whatever else
    names it. One that completed before then is in the copy."""
    copy = _Copy(monkeypatch, _copy())
    erased = {"scope_kind": "user_id", "scope_value": "u1"}
    refusal = _refusal(POINT - timedelta(minutes=30)) | erased
    rc = _run(_record(tmp_path, refusal, _late(AFTER)), apply=False, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert "an erasure of the user_id of o completed at line 3 of" in captured.out
    assert f"erasures; send `erasure.request` for it again{_TIED}\n" in captured.out
    assert "1 erasures are not carried" in captured.err
    # A refusal line of its scope, and the copy's row of it, name the same erasure.
    copy.open = [{"id": "e-old", "org": "o", "scope_type": "user_id", "scope_value": "u1"}]
    for n, entries in enumerate(((_refusal(AFTER) | erased, _late(AFTER)), (_late(AFTER),))):
        again = tmp_path / str(n)
        again.mkdir()
        rc = _run(_record(again, *entries), apply=False, ch=copy.ch)
        assert rc == restore_carry.UNCARRIED_EXIT
        captured = capsys.readouterr()
        assert "the copy holds erasure e-old (o user_id, in_progress)" in captured.out
        assert "1 erasures are not carried" in captured.err
    copy.open = []
    before = tmp_path / "before"
    before.mkdir()
    assert _run(_record(before, _late(BEFORE)), apply=False, ch=copy.ch) == 0
    assert "completed at line" not in capsys.readouterr().out
    # A speaker's is sent again from its preview; two shown as `-` are two.
    shown = tmp_path / "shown"
    shown.mkdir()
    speaker = _late(AFTER, "e-sp", scope_type="speaker", scope_value="")
    mirrors = [_late(AFTER, f"e-m{n}", scope_type="namespace", scope_value="-") for n in (1, 2)]
    rc = _run(_record(shown, speaker, *mirrors), apply=False, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert "erasures; run `erasure.speaker_preview` for the speaker again" in captured.out
    assert "3 erasures are not carried" in captured.err


def test_an_unfinished_speaker_erasure_of_the_copy_fences_no_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The intake wait leaves a speaker's erasure out: no carried delete fails on it."""
    copy = _Copy(monkeypatch, _copy())
    copy.open = [{"id": "e-open", "org": "o", "scope_type": "speaker"}]
    rc = _run(_record(tmp_path, _refusal(AFTER)), apply=False, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    out = capsys.readouterr().out
    assert "run `erasure.speaker_preview` for the speaker again, and send" in out
    assert "fails while it runs" not in out


def test_an_unfinished_session_erasure_of_the_copy_is_to_send_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It fences no write, so nothing fails on it while the session's turns are served."""
    copy = _Copy(monkeypatch, _copy())
    copy.open = [{"id": "e-open", "org": "o"} | _SESSION]
    rc = _run(_record(tmp_path, _refusal(AFTER)), apply=False, ch=copy.ch)
    assert rc == restore_carry.UNCARRIED_EXIT
    assert "send `erasure.request` for the session again" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("head", "cleared"),
    [
        # Other quotes than the store's head: the evidence goes, the terms stay.
        ({"holds_quotes": 1, "holds_terms": 1, "quotes": "e" * 64, "terms": "f" * 64}, (1, 0)),
        # Other terms.
        ({"holds_quotes": 1, "holds_terms": 1, "quotes": "d" * 64, "terms": "a" * 64}, (0, 1)),
        ({"holds_quotes": 1, "holds_terms": 1, "quotes": "e" * 64, "terms": "a" * 64}, (1, 1)),
        # What the store's head holds too, or nothing, as a second run finds it: the
        # caches go all the same.
        ({"holds_quotes": 1, "holds_terms": 1, "quotes": "d" * 64, "terms": "f" * 64}, (0, 0)),
        ({"holds_quotes": 0, "holds_terms": 0, "quotes": "e" * 64, "terms": "a" * 64}, (0, 0)),
    ],
)
def test_the_copy_s_head_keeps_the_value_the_store_serves_and_loses_what_its_redaction_cleared(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: dict[str, Any],
    cleared: tuple[int, int],
) -> None:
    """Equal values need not share their evidence. v4 held a private quote; the store
    wrote another value, then v4's again without the quote, and redacted v4: its head
    serves v4's value, and the redaction left it. The copy's head is v4 with its quote:
    its quotes (evidence, rejection reason, set-aside note) or its terms have another
    digest than the store's head's. Its value stays, and the part that differs goes, with
    the key's cached answers and precedents, which `memory.redact` deleted, and its
    `memory.redact` row is written before the head's rows. A head that holds what the
    store's head holds beside it, or nothing, as a second run finds it, keeps all of it,
    and loses those caches all the same: the store's redaction deleted them whatever it
    cleared, and the copy holds its backup's, or those written since an earlier apply."""
    import server.memory.store as memory_repo
    from server.observability import audit

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0} for m, v in params["pairs"]
        ]

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "served": '"approved"', **head} for m, v in params["pairs"]
        ]

    ch = RecordingCH().on("FROM loom.memory FINAL", heads)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    beside = {"head_quotes": "d" * 64, "head_terms": "f" * 64}
    entry = _redaction(AFTER) | {"head_keeps": 1} | beside
    target = SimpleNamespace(
        memory_id=entry["memory_id"],
        namespace="n",
        agent="a",
        user_id="u1",
        session_id="-",
        memory_key="k",
        redacted_at=None,
        memory_type="semantic",
        tags=[],
    )
    scrubbed: list[tuple[Any, ...]] = []
    writes: list[str] = []

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return target

    async def scrub_beside(
        key: tuple[str, ...], memory_id: str, version: int, *, quotes: bool, terms: bool, **_: Any
    ) -> int:
        scrubbed.append((key, memory_id, version, int(quotes), int(terms)))
        writes.append("scrub_beside_value")
        return 2

    def deleter(name: str) -> Any:
        async def delete(org: str, memory_key: str, *, apply: bool = True, **_: Any) -> int:
            assert (org, memory_key) == ("o", "k")
            if apply:  # the dry run counts them
                writes.append(name)
            return 0

        return delete

    caches = (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    )
    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(memory_repo, "scrub_beside_value", scrub_beside)
    for name in caches:
        monkeypatch.setattr(memory_repo, name, deleter(name))
    emit = audit.emit_strict  # the copy's recorder

    async def audited(op: str, **kwargs: Any) -> str:
        writes.append(op)
        return await emit(op, **kwargs)

    monkeypatch.setattr(audit, "emit_strict", audited)
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    dry = capsys.readouterr().out
    assert scrubbed == writes == [] and copy.audits == []
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    line = f"v4 at {_iso(AFTER)}: "
    assert copy.names() == []  # no redaction of the value
    heads_read = copy.ch.statements("FROM loom.memory FINAL")
    assert heads_read and all("toJSONString((entities, concepts))" in r.sql for r in heads_read)
    kept = "its value kept, which the store's head still serves"
    assert f"{line}would issue, {kept}\n" in dry
    assert f"{line}issued, {kept}\n" in out
    if any(cleared):
        assert scrubbed == [(("o", "n", "a", "u1", "-", "k"), entry["memory_id"], 4, *cleared)]
    else:
        assert scrubbed == []
    # The audit row before the head's rows: until those are rewritten, a run again
    # finds it not done.
    assert writes == [*caches, "memory.redact", *(["scrub_beside_value"] if any(cleared) else [])]
    ((op, row),) = copy.audits
    assert op == "memory.redact" and row["subject"]["restore_carry"] is True
    assert (row["subject"]["memory_id"], row["subject"]["version"]) == (entry["memory_id"], 4)


def test_the_copy_s_head_kept_still_loses_the_shared_copies_the_record_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The store redacted v4 after promoting it to s1, then wrote v4's value again at the
    private key, unpromoted: its head serves v4's text, and its shared search serves none.
    The copy's head is v4, which stays, and the shared copy the record names goes whatever
    the head keeps, with the cached answers of its key, which the store's redaction
    deleted too: the dry run counts it, the apply scrubs it, and the `memory.redact` row
    names it, which a later export carries."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0} for m, v in params["pairs"]
        ]

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        same = {"holds_quotes": 0, "holds_terms": 0, "quotes": "", "terms": ""}
        return [
            {"mid": m, "version": v, "served": '"approved"', **same} for m, v in params["pairs"]
        ]

    ch = RecordingCH().on("FROM loom.memory FINAL", heads)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    entry = _redaction(AFTER) | {"head_keeps": 1, "shared": [["s1", 3, 5]]}
    target = SimpleNamespace(
        memory_id=entry["memory_id"],
        namespace="n",
        agent="a",
        user_id="u1",
        session_id="-",
        memory_key="k",
        redacted_at=None,
        memory_type="semantic",
        tags=[],
    )
    scrubs: list[tuple[bool, list[tuple[str, int, int]]]] = []
    cleared: list[str] = []

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return target

    async def scrub_shared(key: Any, sha: str, head: Any, **kwargs: Any) -> Any:
        assert (key, sha, head, kwargs["named_only"]) == (
            ("o", "n", "a", "u1", "-", "k"),
            "c" * 64,
            None,
            True,
        )
        scrubs.append((kwargs["apply"], list(kwargs["carried"])))
        return True, {"s1"}

    async def delete(org: str, memory_key: str, *, apply: bool = True, **_: Any) -> int:
        if apply:
            cleared.append(memory_key)
        return 0

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(curation, "_scrub_shared_copies", scrub_shared)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, delete)
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert scrubs == [(False, [("s1", 3, 5)])] and cleared == [] and copy.audits == []
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: issued, its value kept, which the store's head still " in out
    assert scrubs[1:] == [(False, [("s1", 3, 5)]), (True, [("s1", 3, 5)])]
    assert cleared == ["k"] * 3 + ["s1"] * 3
    ((op, row),) = copy.audits
    assert op == "memory.redact" and row["subject"]["shared"] == [["s1", 3, 5]]


def test_the_copy_s_head_kept_loses_the_change_requests_the_store_s_redaction_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The copy's head is v4, whose text the store's head serves: it stays, and the change
    requests on its key go, as the store's redaction deleted them. Those asked by the end
    of the redaction, within the ledger's bound on the clocks' skew, are the ones it could
    have deleted: the dry run counts them and leaves them, the apply deletes them."""
    import server.memory.store as memory_repo

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0} for m, v in params["pairs"]
        ]

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "served": '"approved"', **_NOTHING_BESIDE}
            for m, v in params["pairs"]
        ]

    ch = RecordingCH().on("FROM loom.memory FINAL", heads)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    copy.requests = {("a", "u1", "-", "k"): [AFTER.replace(tzinfo=None)]}
    entry = _redaction(AFTER) | {"head_keeps": 1}
    target = SimpleNamespace(
        memory_id=entry["memory_id"],
        namespace="n",
        agent="a",
        user_id="u1",
        session_id="-",
        memory_key="k",
        redacted_at=None,
        memory_type="semantic",
        tags=[],
    )

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return target

    async def none(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, none)

    def asked(kind: str) -> list[dict[str, Any]]:
        return [
            c.params
            for c in copy.ch.calls
            if c.kind == kind and "loom.memory_change_requests" in c.sql
        ]

    through = AFTER.replace(tzinfo=None) + _ASKED_MARGIN
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert "would issue, its value kept" in capsys.readouterr().out
    assert [p["through"] for p in asked("query_all")] == [through] and not asked("execute")
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert "issued, its value kept" in capsys.readouterr().out
    (deleted,) = asked("execute")
    assert (deleted["keys"], deleted["through"]) == ([("a", "u1", "-", "k")], through)


@pytest.mark.parametrize(
    ("store_holds", "dropped"),
    [
        # The store wrote another decision, then v4's text again under another maker, and
        # redacted v4: its redaction deleted v4's record, and its head has one of its own.
        (["r-y"], ["r-x"]),
        # A pin copied v4 forward with its record, which the store's head keeps.
        (["r-old", "r-x"], []),
    ],
)
def test_the_copy_s_head_loses_the_typed_records_the_store_s_redaction_deleted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    store_holds: list[str],
    dropped: list[str],
) -> None:
    """Equal decision text need not name the same maker. The copy's head is v4, whose
    text the store's head serves, with nothing beside its value to clear: its records
    written with it, or stating its text, that the store holds none of (`head_records`)
    are deleted and its value stays; a record of an older version stays, and so does one
    the store's head keeps. The key's caches go either way. A second run finds the first
    run's row, written once those were deleted, and nothing else to clear: it issues
    nothing."""
    import server.memory.store as memory_repo
    from server.core import namespace_write_marks
    from server.memory.domain.redaction_lineage import RecordStamp, Version

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0} for m, v in params["pairs"]
        ]

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        row = {"served": '"approved"', **_NOTHING_BESIDE}
        return [{"mid": m, "version": v, **row} for m, v in params["pairs"]]

    applied: list[dict[str, Any]] = []  # the apply's rows since the export
    ch = RecordingCH().on("FROM loom.memory FINAL", heads)
    ch.on("AS version, max(ts) AS last FROM loom.audit_log", lambda sql, params: applied)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    entry = _redaction(AFTER) | {"head_keeps": 1, "head_records": store_holds}
    entry |= {"sha": _decision_sha("A")}
    target = SimpleNamespace(
        memory_id=entry["memory_id"],
        namespace="n",
        redacted_at=None,
        **_KEY,
        memory_type="decision",
        tags=[],
    )
    held = {
        "r-old": RecordStamp("r-old", 2, _decision("B"), "decision"),
        "r-x": RecordStamp("r-x", 4, _decision("A"), "decision"),
    }
    purged: list[tuple[Any, ...]] = []
    writes: list[str] = []

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return target

    async def kind_records(key: tuple[str, ...], schemas: list[str], **_: Any) -> list[Any]:
        assert key == ("o", "n", "a", "u1", "-", "k") and list(schemas) == ["decision"]
        return list(held.values())

    async def key_versions(key: tuple[str, ...], memory_ids: list[str], **_: Any) -> list[Any]:
        return [Version(2, _decision_sha("B")), Version(4, _decision_sha("A"))]

    async def purge(org: str, ns: str, key: str, ids: list[str], schemas: Any, **_: Any) -> None:
        purged.append((org, ns, key, list(ids), list(schemas)))
        writes.append("purge_kind_records")
        for i in ids:
            held.pop(i)

    async def bump(org: str, namespace: str, plane: str, **_: Any) -> None:
        writes.append(f"bump {plane}")

    async def nothing(*args: Any, **_: Any) -> int:
        return 0

    async def scrub_beside(*args: Any, **_: Any) -> int:
        writes.append("scrub_beside_value")
        return 0

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(memory_repo, "kind_records", kind_records)
    monkeypatch.setattr(memory_repo, "key_versions", key_versions)
    monkeypatch.setattr(memory_repo, "purge_kind_records", purge)
    monkeypatch.setattr(memory_repo, "scrub_beside_value", scrub_beside)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, nothing)
    path = _record(tmp_path, entry)
    line = f"v4 at {_iso(AFTER)}: "
    kept = "its value kept, which the store's head still serves"
    assert _run(path, apply=False, ch=copy.ch) == 0
    dry = capsys.readouterr().out
    assert purged == [] and copy.audits == []
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert copy.names() == []  # no redaction of the value
    assert f"{line}would issue, {kept}\n" in dry and f"{line}issued, {kept}\n" in out
    if dropped:
        assert purged == [("o", "n", "k", dropped, ["decision"])] and sorted(held) == ["r-old"]
        assert writes == ["purge_kind_records", "bump record"]  # nothing beside the value
    else:
        assert purged == [] and writes == []
    ((op, _),) = copy.audits
    assert op == "memory.redact"
    applied.append({"mid": entry["memory_id"], "version": 4, "last": NOW})
    # The dry run counts the caches, finds none, and skips the head as the apply does,
    # which writes no record of a removal it does not make.
    from server.core import governance_journal

    recorded: list[str] = []

    async def record(changes: Any, **_: Any) -> list[str]:
        recorded.extend(c.kind for c in changes)
        return [c.record_id for c in changes]

    monkeypatch.setattr(governance_journal, "record", record)
    skipped = "skipped: the copy's head, whose text the store's head still serves"
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert f"{line}{skipped}\n" in capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert f"{line}{skipped}\n" in capsys.readouterr().out
    assert len(purged) == (1 if dropped else 0) and len(copy.audits) == 1
    assert recorded == []
    # A restore of the cache tables alone brings a precedent back: it goes again.

    async def one(*args: Any, **_: Any) -> int:
        return 1

    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", one)
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert f"{line}would issue, {kept}\n" in capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert f"{line}issued, {kept}\n" in capsys.readouterr().out and len(copy.audits) == 2
    assert recorded == ["memory.redact"]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_copy_s_heads_read_tells_what_each_holds_beside_its_value() -> None:
    """On clickhouse-local. Equal values need not share their evidence: a head with
    evidence or a rejection reason holds quotes, one with entities or concepts terms, and
    one with none of them holds nothing beside the value. The digest of each, which the
    export reads of the store's head the same way, tells two heads that hold the same
    from two that differ, each part on its own."""
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    held: dict[int, dict[str, Any]] = {
        1: {"evidence": "a private quote", "entities": ["alice"]},
        2: {},
        3: {"rejection_reason": "it quotes the value"},
        4: {"entities": ["alice"]},
        5: {"concepts": ["ssn"]},
        6: {"evidence": "a private quote", "entities": ["alice"]},
        7: {"evidence": "another quote", "entities": ["alice"]},
    }
    rows = [_version_row("ns1", f"k{v}", _M, v, "a" * 64, **c) for v, c in held.items()]
    setup = [clickhouse_local.ddl("memory"), *(_insert("memory", r) for r in rows)]
    sql = restore_carry._COPY_HEADS.format(
        served=SERVED_VALUE,
        holds_quotes=redaction.HOLDS_QUOTES,
        holds_terms=redaction.HOLDS_TERMS,
        quotes=redaction.QUOTES_DIGEST,
        terms=redaction.TERMS_DIGEST,
    )
    got = clickhouse_local.run(setup, sql, {"org": "o", "pairs": [(_M, v) for v in held]})
    by = {int(r["version"]): r for r in got}
    assert {v: int(r["holds_quotes"]) for v, r in by.items()} == {
        v: int(v in (1, 3, 6, 7)) for v in held
    }
    assert {v: int(r["holds_terms"]) for v, r in by.items()} == {
        v: int(v in (1, 4, 5, 6, 7)) for v in held
    }
    assert by[1]["quotes"] == by[6]["quotes"] != by[7]["quotes"]
    assert by[1]["terms"] == by[6]["terms"] == by[7]["terms"] == by[4]["terms"]
    assert by[2]["quotes"] == by[4]["quotes"] != by[3]["quotes"]


@pytest.mark.parametrize(
    ("held", "head", "target", "unscrubbed", "keeps", "status"),
    [
        ([], False, True, True, 0, f"issued, {restore_carry._ROW_ONLY}"),
        ([{"redacted_at": NOW, "kept": 0}], False, True, True, 0, "skipped: redacted in the copy"),
        (
            [{"redacted_at": None, "kept": 0}],
            False,
            False,
            True,
            0,
            "skipped: the copy does not hold the version",
        ),
        # A mark on one physical row of a version the copy's history serves unmarked, a
        # marked row followed by an unmarked copy of it: `find_history_target` prefers the
        # marked row, and no earlier entry of this run scrubbed it, so it is scrubbed.
        ([{"redacted_at": None, "kept": 0}], False, True, False, 0, "issued"),
        ([{"redacted_at": None, "kept": 0}], False, True, True, 0, "issued"),
        ([{"redacted_at": None, "kept": 0}], True, True, True, 0, "issued"),
        # The store's head serves the version's text: the copy's head keeps it, and the
        # copy's history does not.
        (
            [{"redacted_at": None, "kept": 0}],
            True,
            True,
            True,
            1,
            "issued, its value kept, which the store's head still serves",
        ),
        ([{"redacted_at": None, "kept": 0}], False, True, True, 1, "issued"),
    ],
)
def test_a_carried_redaction_scrubs_a_version_the_copy_serves_unscrubbed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    held: list[dict[str, Any]],
    head: bool,
    target: bool,
    unscrubbed: bool,
    keeps: int,
    status: str,
) -> None:
    """A redaction records no refusal: the copy of a backup from before it serves the
    text again, through `memory.history` among others, and as the key's head when the
    write that replaced the version was lost with the restore. That head is scrubbed in
    place (`scrub_head`), past the op's gates, unless the store's head serves the text."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": m, "version": v, **h} for m, v in params["pairs"] for h in held]

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [
            {"mid": m, "version": v, "served": '"text"', **_NOTHING_BESIDE}
            for m, v in params["pairs"]
        ]
        return rows if head else []

    def ended(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # A redacted version an apply's redaction ended: its audit row says so.
        mid, last = _redaction(AFTER)["memory_id"], NOW + timedelta(minutes=1)
        row = {"mid": mid, "version": 4, "last": last}
        return [row] if held and held[0]["redacted_at"] else []

    ch = RecordingCH().on("FROM loom.memory FINAL", heads).on("FROM loom.audit_log", ended)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        redacted_at = None if unscrubbed else NOW
        return (
            SimpleNamespace(
                memory_id=memory_id,
                namespace="n",
                redacted_at=redacted_at,
                **_KEY,
                memory_type="semantic",
                tags=[],
            )
            if target
            else None
        )

    async def redact(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return SimpleNamespace(redacted=True, refused_head=False, redacted_at=None), ()

    async def no_cache(org: str, memory_key: str, **_: Any) -> int:
        return 0

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(curation, "redact_version_with_copies", redact)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, no_cache)
    entry = _redaction(AFTER) | {"head_keeps": keeps}
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    dry = capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert f"v4 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    # The dry run says what the apply does, but for what only the apply reads again.
    if not held:
        would = f"would issue, {restore_carry._ROW_ONLY}"
    elif held[0]["redacted_at"]:
        would = "skipped: redacted in the copy"
    elif head and keeps:
        would = "would issue, its value kept, which the store's head still serves"
    else:
        would = "would issue"
    assert f"v4 at {_iso(AFTER)}: {would}\n" in dry
    read = copy.ch.statements("AND (memory_id, version) IN")[0]
    marks = {"carried": "restore-carry:", "kept": "@redaction/"}
    assert read.params == {"org": "o", "pairs": [(entry["memory_id"], 4)], **marks}
    if status == "issued":
        ((args, kwargs),) = calls
        assert args[0] == "o" and args[2] == 4
        assert kwargs == {
            "memory_id": entry["memory_id"],
            "reason": "leak",
            "redacted_by": "human:erin",
            "gated": False,
            "scrub_head": head,
            # Receivers heard of the redaction the record carries.
            "announce": False,
            "restored": True,
            "shared_carried": [],
            "shared_bounds": [],
            "kept_records": [],
            "shared_used": set(),
            # The change requests it deletes: asked by its end, within the clocks' bound,
            # but those the store holds, of which the record names none.
            "requests_through": AFTER.replace(tzinfo=None) + _ASKED_MARGIN,
            "requests_kept": KeptAsks(
                {("a", "u1", "-", "k"): set()}, AFTER.replace(tzinfo=None) - _ASKED_MARGIN
            ),
            # A copy of its text promoted past its second and the clocks' bound is later.
            "shared_promoted_by": restore_carry._second_end_ns(AFTER + restore_carry.clock_skew()),
            "shared_kept": None,  # the record names none
            "reason_mark": "leak|human:erin",  # the store's mark, as it is
            "stated_only": False,
        }
        (audit,) = [a for op, a in copy.audits if op == "memory.redact"]
        assert audit["subject"]["redacted_by"] == "human:erin" and audit["namespace"] == "n"
    elif status.startswith(("skipped: scrubbed with", "issued, its value kept")) or not held:
        # The kept head's row: a later export carries it by that row (`_KEPT_HEADS`); of a
        # version the copy lacks, the row the apply kept of it ends it.
        (audit,) = [a for op, a in copy.audits if op == "memory.redact"]
        assert calls == [] and audit["subject"]["version"] == 4
        assert len(copy.redacted) == (0 if held else 1)
    else:
        assert calls == [] and copy.audits == []


@pytest.mark.parametrize("ended", [False, True])
def test_a_kept_row_of_a_version_the_copy_lacked_is_scrubbed_again_until_its_redaction_ended(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ended: bool,
) -> None:
    """The copy holds the version only by the history row an earlier apply kept of it,
    which it writes before it scrubs. With no `memory.redact` row of that apply's, which
    it writes once they are scrubbed, it stopped in between: the apply scrubs what the
    version's key and text select again, and ends it. With that row, it finds the version
    redacted."""
    import server.memory.store as memory_repo

    mid = _redaction(AFTER)["memory_id"]

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": AFTER, "kept": 1} for m, v in params["pairs"]
        ]

    def done(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": mid, "version": 4, "last": NOW + timedelta(minutes=1)}] if ended else []

    async def no_cache(org: str, memory_key: str, **_: Any) -> int:
        return 0

    ch = RecordingCH().on("FROM loom.memory FINAL", []).on("FROM loom.audit_log", done)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, no_cache)
    key = ("o", "n", "a", "u1", "-", "k")
    copy.texts[key] = (True, set())
    assert _run(_record(tmp_path, _redaction(AFTER)), apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    if ended:
        assert f"v4 at {_iso(AFTER)}: skipped: redacted in the copy\n" in out
        assert copy.absent == [] and copy.audits == []
        return
    only = "only the rows its key and text select: the copy does not hold the version"
    assert f"v4 at {_iso(AFTER)}: issued, {only}\n" in out
    assert len(copy.absent) == 1 and copy.texts[key] == (False, set())
    assert [op for op, _ in copy.audits] == ["memory.redact"]


def test_a_carried_redaction_of_a_version_the_copy_lacks_scrubs_what_its_key_and_text_select(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backup that copied the memory tables before a version was written, and other
    tables after, holds rows of its text that the store's redaction scrubbed: the key's
    search rows, a shared copy promoted from the key, answers cached from it. The copy does
    not hold the version: the apply scrubs what the entry's identity and hash select, and
    deletes the cached answers and precedents of the key and of the shared copy's key, then
    writes the version's history row as the redaction leaves it, with the record schemas
    and shared copies the record names in its trace, and its `memory.redact` row; the dry
    run counts them and writes nothing; the next apply finds none and skips the entry, as
    the dry run does, keeping only the version's row. A copy of its text on the key that
    the redaction marked too is an entry of its own, whose rows the first entry's run
    already took, and whose row the apply keeps too."""
    import server.memory.store as memory_repo

    held = {
        "delete_llm_response_cache_by_key": {"k": 1, "shared-k": 1},
        "delete_code_answers_by_key": {},
        "delete_ask_precedents_by_key": {"k": 2},
    }
    asked: list[tuple[str, str, str]] = []

    def deleting(name: str) -> Any:
        async def delete(org: str, memory_key: str, *, apply: bool, **_: Any) -> int:
            asked.append((name, org, memory_key))
            n = held[name].get(memory_key, 0)
            if apply:
                held[name][memory_key] = 0
            return n

        return delete

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND (memory_id, version) IN", [])))
    key = ("o", "n", "a", "u1", "-", "k")
    copy.texts[key] = (True, {"shared-k"})
    for name in held:
        monkeypatch.setattr(memory_repo, name, deleting(name))
    entry = _redaction(AFTER)
    path = _record(tmp_path, entry, entry | {"version": 5})
    line, copied = f"v4 at {_iso(AFTER)}: ", f"v5 at {_iso(AFTER)}: "
    only = "only the rows its key and text select: the copy does not hold the version"

    def kept(apply: bool) -> str:
        return f"{'issued' if apply else 'would issue'}, {restore_carry._ROW_ONLY}\n"

    # One read of each key a run: the entry's own, then the shared copy's.
    each = [(name, "o", k) for k in ("k", "shared-k") for name in held]
    flags = dict.fromkeys(("derived", "shared", "suggestions", "operands"), True)
    flags |= {"shared_carried": []}
    flags |= {"shared_bounds": [], "shared_used": set()}
    flags["shared_promoted_by"] = restore_carry._second_end_ns(AFTER + restore_carry.clock_skew())
    flags["shared_kept"] = None
    assert _run(path, apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"{line}would issue, {only}\n" in out and f"{copied}{kept(False)}" in out
    assert asked == each and copy.texts[key] == (True, {"shared-k"})
    assert copy.absent == [(key, entry["memory_id"], "c" * 64, {"apply": False, **flags})]
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"{line}issued, {only}\n" in out and f"{copied}{kept(True)}" in out
    assert asked == each * 2 and copy.texts[key] == (False, {"shared-k"})
    assert copy.absent[1:] == [(key, entry["memory_id"], "c" * 64, {"apply": True, **flags})]
    trace = f"restore-carry:{_iso(NOW)}@redaction//"
    assert copy.redacted == [(key, entry["memory_id"], v, trace) for v in (4, 5)]
    assert [(op, a["subject"]["version"]) for op, a in copy.audits] == [
        ("memory.redact", 4),
        ("memory.redact", 5),
    ]
    for apply in (True, False):
        assert _run(path, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        assert f"{line}{kept(apply)}" in out and f"{copied}{kept(apply)}" in out
    # This copy's reads do not see the rows it kept: each apply keeps them again.
    assert len(copy.absent) == 4 and len(copy.audits) == 4 and copy.issued == []
    assert len(copy.redacted) == 4


def test_a_version_the_copy_lacks_takes_the_key_s_change_requests_once_by_its_last_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two redactions of versions the copy lacks, of one key: the first entry takes the
    key's change requests, those asked by the end of the later redaction within the clocks'
    bound, and the second finds them taken, in the dry run as in the apply. One asked past
    the bound stays, as the store keeps it. Each `memory.redact` row the apply writes names
    the later end, which an export of the copy bounds the requests by."""
    import server.memory.store as memory_repo

    async def none(*_: Any, **__: Any) -> int:
        return 0

    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, none)
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND (memory_id, version) IN", [])))
    later = AFTER + timedelta(seconds=30)
    through = later.replace(tzinfo=None) + _ASKED_MARGIN
    asked = [AFTER.replace(tzinfo=None), through + timedelta(seconds=1)]
    copy.requests = {("a", "u1", "-", "k"): asked}
    entry = _redaction(AFTER)
    path = _record(tmp_path, entry, entry | {"version": 5, "at": _iso(later)})
    first, second = f"v4 at {_iso(AFTER)}: ", f"v5 at {_iso(later)}: "

    def requests(kind: str) -> list[dict[str, Any]]:
        return [
            c.params
            for c in copy.ch.calls
            if c.kind == kind and "loom.memory_change_requests" in c.sql
        ]

    for apply in (False, True):
        assert _run(path, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        status = "issued" if apply else "would issue"
        assert f"{first}{status}, {restore_carry._KEY_ROWS}\n" in out
        assert f"{second}{status}, {restore_carry._ROW_ONLY}\n" in out
    assert [p["through"] for p in requests("query_all")] == [through] * 2
    ((deleted),) = requests("execute")
    assert (deleted["keys"], deleted["through"]) == ([("a", "u1", "-", "k")], through)
    assert [a["subject"]["asked_through"] for op, a in copy.audits] == [_iso(later)] * 2


def test_a_record_of_a_copy_carries_a_redaction_an_apply_kept_of_a_version_it_lacked(
    tmp_path: Path,
) -> None:
    """An apply wrote the history row of a version its copy lacked, which holds neither
    the version's type nor its tags, with the record schemas of its typed records and the
    shared copies of its key the store scrubbed in its trace: a record of the copy names
    the redaction with those schemas, and the key's first entry those copies, under the
    store's next version where the copy holds one of its own too, beside the copies the
    copy holds scrubbed. A trace of another kind names none."""
    from server.memory.domain.delete_marks import CarriedRedaction, restore_carry_redaction_trace

    source = "o/n/a/u1/-/k"
    trace = restore_carry_redaction_trace(
        _iso(NOW), CarriedRedaction(("decision",), (("s1", 3, 5), ("s2", 1, 0)))
    )
    shared = [
        {"namespace": "n", "memory_key": "s1", "version": 3, "next_shared_version": 0},
        {"namespace": "n", "memory_key": "s4", "version": 2, "next_shared_version": 0},
    ]
    shared = [c | {"promoted_from": [source]} for c in shared]
    row = {"namespace": "n", **_KEY, "source_trace": trace}
    other = row | {"memory_key": "j", "source_trace": f"restore-carry:{_iso(NOW)}@9/1/x:9:1"}
    lacked = {"memory_type": "", "tags": [], "source_trace": trace}
    ch = _store(shared=shared, redactions=[lacked], applied=[row, other])
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    entries = [json.loads(line) for line in out.read_text().splitlines()[1:-1]]
    (redaction,) = [e for e in entries if e["kind"] == "redaction"]
    assert redaction["record_schemas"] == ["decision"]
    assert redaction["shared"] == [["s1", 3, 5], ["s2", 1, 0], ["s4", 2, 0]]


def test_a_redaction_entry_carries_its_key_s_scrubbed_shared_copies_and_a_kind_s_history(
    tmp_path: Path,
) -> None:
    """A redaction entry names the shared copies promoted from its key, in its namespace,
    that hold the scrubbed value, by key, version and the next shared version of the copy's
    key, and by key and version those the store holds unscrubbed, which the apply leaves: a
    copy promoted from another key is that key's. One of a version a typed record
    may copy, a decision's here, carries the key's history in the store and the ids of the
    records the store holds of the key; neither its type nor its tags."""
    source = "o/n/a/u1/-/k"
    shared = [
        {"namespace": "n", "memory_key": "s1", "version": 3, "next_shared_version": 5},
        {"namespace": "n", "memory_key": "s2", "version": 1, "next_shared_version": 0},
        {"namespace": "m", "memory_key": "s3", "version": 1, "next_shared_version": 0},
    ]
    sources = [[source, "o/n/a/u1/-/other"], ["o/n/a/u1/-/other"], [source]]
    shared = [c | {"promoted_from": f} for c, f in zip(shared, sources, strict=True)]
    since = {"namespace": "n", "memory_key": "s1", "version": 5, "promoted_from": [source]}
    record = {"rid": str(uuid.UUID(int=4)), "first_version": 2, "fields": _decision("A")}
    sha = _decision_sha("A")
    history = [
        {"version": 3, "sha": "e" * 64, "tomb": 0, "red": 1},
        {"version": 2, "sha": sha, "tomb": 0, "red": 1},
    ]
    decision = {"memory_type": "decision", "sha": sha, "head_sha": "", "head_served": ""}
    # v2's call stopped before its records, and a record was written after its mark.
    stopped = decision | {"ended": 0, "ended_at": None}
    later = {"rid": str(uuid.UUID(int=5)), "first_version": 10**19, "fields": _decision("B")}
    ch = _store(
        shared=shared,
        unscrubbed=[since],
        redactions=[stopped, decision | {"version": 3, "sha": "e" * 64}],
        history=history,
        records=[record | {"schema": "decision"}, later | {"schema": "decision"}],
    )
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    entries = [json.loads(line) for line in out.read_text().splitlines()[1:-1]]
    first, second = [e for e in entries if e["kind"] == "redaction"]
    for redaction in (first, second):
        assert redaction["record_schemas"] == ["decision"]
        assert "memory_type" not in redaction and "tags" not in redaction
    # The key's shared copies and history, on its first entry alone: one read of each.
    assert first["shared"] == [["s1", 3, 5]] and "shared" not in second
    assert first["shared_kept"] == [["s1", 5]] and "shared_kept" not in second
    carries = restore_carry._key_carries(out)
    assert carries["shared_kept"] == {restore_carry._entry_key(first): {("s1", 5)}}
    # Each version with its hash, whether it deletes the key and whether it is redacted.
    versions = [[2, sha, False, True], [3, "e" * 64, False, True]]
    assert first["key_history"] == versions and "key_history" not in second
    assert len(ch.statements("redacted_at IS NOT NULL AS red")) == 1
    # v2's call stopped: of the store's records, the one first stamped at 2 is v2's, which
    # it did not keep, and the later one stays. v3's ended: it kept every one the store
    # holds.
    kept = [str(uuid.UUID(int=4)), str(uuid.UUID(int=5))]
    assert first["head_records"] == kept[1:] and second["head_records"] == kept
    (read,) = ch.statements("AS next_shared_version")
    assert read.params == {"org": "o", "redacted": '"[REDACTED]"'}


def test_a_redaction_that_stopped_kept_what_the_key_held_since_its_mark() -> None:
    """The store wrote v10 (A, record R1) and v20 (B, R2), marked v10, and stopped before
    its records; it wrote v30 (A again, R3) and v40 (C, R4) since. As the key stood at the
    mark, R1 is v10's, which the redaction did not keep; R3 states A but came after it, a
    later write's, and stays. A call that ended kept every record the store holds."""
    from server.memory.domain.redaction_lineage import RecordStamp, Version

    base = int(datetime(2000, 1, 1, tzinfo=UTC).timestamp()) * 10**9
    seconds = (5, 8, 20, 30)  # of v10, v20, v30 and v40, each version and its record
    texts = list(zip(seconds, "ABAC", strict=True))
    history = [Version(base + s * 10**9, _decision_sha(o)) for s, o in texts]
    records = [
        RecordStamp(f"R{i}", base + s * 10**9 + 1, _decision(o), "decision")
        for i, (s, o) in enumerate(texts, start=1)
    ]
    entry = {"version": base + 5 * 10**9, "at": "2000-01-01T00:00:10+00:00", "ended_at": ""}
    entry |= {"redaction_reason": "pii|bob", "namespace": "n", "sha": _decision_sha("A")}
    kept = restore_carry._kept_records(records, ["decision"], history, entry)
    assert kept == ["R2", "R3", "R4"]
    ended = entry | {"ended_at": "2000-01-01T00:00:11+00:00"}
    assert restore_carry._kept_records(records, ["decision"], history, ended) == [
        "R1",
        "R2",
        "R3",
        "R4",
    ]


def test_a_person_erasure_s_scrub_deleted_the_records_that_state_its_text_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person erasure keeps a decision and scrubs its v10 (A), whose record it emptied
    (R1 states nothing now) or, where its text stayed, deleted. Its mark's reason is one
    `memory.redact` refuses from a caller, and no `memory.redact` row ends it: the export
    says it kept R1, and the apply, over a copy that holds a record of each, takes the one
    that states A and leaves the one stamped with the version alone, on every path that
    judges records. So does a source removal's scrub of a version it purged. Another
    redaction of v10 takes both."""
    import server.memory.store as memory_repo
    from server.memory.app import curation
    from server.memory.domain.redaction_lineage import (
        ERASURE_SCRUB_REASON,
        SOURCE_REMOVAL_SCRUB_REASON,
        RecordStamp,
        Version,
    )

    history = [Version(10, _decision_sha("A")), Version(20, _decision_sha("C"))]
    records = [
        RecordStamp("emptied", 11, json.dumps({"scrubbed": True}), "decision"),
        RecordStamp("stating", 12, _decision("A"), "decision"),
    ]

    async def held(*_: Any, **__: Any) -> list[RecordStamp]:
        return records

    async def versions(*_: Any, **__: Any) -> list[Version]:
        return history

    async def heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(memory_repo, "kind_records", held)
    monkeypatch.setattr(memory_repo, "key_versions", versions)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(curation, "record_schemas", lambda _target: ["decision"])
    target = SimpleNamespace(namespace="n", agent="a", user_id="u1", session_id="-", memory_key="k")

    def taken(reason: str) -> list[set[str]]:
        entry = _redaction(AFTER) | {"version": 10, "record_schemas": ["decision"]}
        entry |= {"redaction_reason": reason, "ended_at": "", "sha": _decision_sha("A")}
        key = restore_carry._entry_key(entry)

        def run() -> Any:
            return SimpleNamespace(
                ch=None, shared={}, taken=set(), histories={key: history}, apply=False
            )

        ids = {r.record_id for r in records}
        kept = restore_carry._kept_records(records, ["decision"], history, entry)
        beside = asyncio.run(
            restore_carry._records_dropped(run(), entry, target)  # type: ignore[arg-type]
        )
        absent, call = run(), run()
        asyncio.run(restore_carry._absent_records(absent, entry))
        asyncio.run(restore_carry._call_takes(call, entry, {"head": False}))
        return [
            ids - set(kept),
            set(beside),
            *({t[-1] for t in r.taken if t[0] == "record"} for r in (absent, call)),
        ]

    assert taken(f"{ERASURE_SCRUB_REASON}|human:t") == [{"stating"}] * 4
    assert taken(f"{SOURCE_REMOVAL_SCRUB_REASON}|human:t") == [{"stating"}] * 4
    assert taken("pii|human:t") == [{"emptied", "stating"}] * 4


def test_a_redaction_under_the_shadow_ties_a_record_by_its_text_alone() -> None:
    """Every typed record is stored under the target, whose versions tie it by stamp and
    text. A version stored under the derived shadow is none of them: its redaction deleted
    the record that states its text and no version of the target's, and left the one stamped
    beside a version of the target."""
    from server.memory.domain.redaction_lineage import RecordStamp, Version

    history = [Version(10, _decision_sha("B"))]
    records = [
        RecordStamp("shadow's", 11, _decision("A"), "decision"),
        RecordStamp("target's", 12, _decision("B"), "decision"),
    ]
    entry = _redaction(AFTER) | {"version": 10, "sha": _decision_sha("A")}

    def tied(namespace: str) -> list[str]:
        e = entry | {"namespace": namespace}
        return restore_carry._tied_records(e, history, [10], records, live=None)

    assert tied("n~derived") == ["shadow's"]
    assert tied("n") == ["target's"]


def test_a_redaction_whose_mark_deleted_the_key_kept_no_head_s_record() -> None:
    """A `memory.redact` call that may have stopped judged the records as the key stood at
    its mark: with a tombstone as its newest version the key had no head, so the record of
    the redacted version's text went, which a live head of that text would have kept."""
    from server.memory.domain.redaction_lineage import RecordStamp, Version

    sha = _decision_sha("A")
    records = [RecordStamp("r1", 11, _decision("A"), "decision")]
    entry = _redaction(AFTER) | {"version": 10, "sha": sha, "ended_at": ""}
    first = Version(10, sha, redacted=True)
    for tombstoned, kept in ((True, []), (False, ["r1"])):
        history = [first, Version(20, sha, tombstoned=tombstoned)]
        assert restore_carry._kept_records(records, ["decision"], history, entry) == kept


def test_an_expiry_s_mark_names_no_redaction_call() -> None:
    """The mark of an `anonymize` expiry is no call's reason and actor: the rows the carried
    call scrubs beside the expired one store neither."""
    from server.memory.domain.expire_reasons import ANONYMIZED_REASON

    assert restore_carry._reason_mark({"redaction_reason": "leak|human:t"}) == "leak|human:t"
    for mark in (ANONYMIZED_REASON, f"{ANONYMIZED_REASON}:2027-01-01|worker"):
        assert restore_carry._reason_mark({"redaction_reason": mark}) == "|"


def test_a_carried_redaction_s_requests_go_under_both_names_of_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.redact` deletes the change requests on its key under the target and the
    derived shadow, whichever name the version is stored under: so does the carry, by the
    redaction's time and less those the store kept, which the dry run only counts."""
    from server.memory.app import curation
    from server.memory.store import change_requests

    asked: list[tuple[str, list[str], Any, datetime, Any]] = []

    async def held(org: str, names: Any, keys: Any, *, through: Any, kept: Any, ch: Any) -> bool:
        asked.append(("held", list(names), keys, through, kept))
        return True

    async def purge(org: str, names: Any, keys: Any, *, through: Any, kept: Any, ch: Any) -> None:
        asked.append(("purge", list(names), keys, through, kept))

    monkeypatch.setattr(change_requests, "held_on_keys", held)
    monkeypatch.setattr(change_requests, "purge_keys", purge)
    through = datetime(2026, 1, 1)
    of = [("a", "u", "-", "k")], through, None
    for namespace in ("n", "n~derived"):
        for apply in (False, True):
            asked.clear()
            key = ("o", namespace, "a", "u", "-", "k")
            assert asyncio.run(curation.purge_change_requests(key, apply=apply, through=through))
            ops = ["held", "purge"] if apply else ["held"]
            assert asked == [(op, ["n", "n~derived"], *of) for op in ops]


def test_a_dry_run_takes_what_a_held_version_s_call_would(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For the dry run, of a version the copy holds under its head: the record the copy's
    history ties to it, less the store's kept one, and the shared copies the call would
    take are taken, so a later entry of the key leaves them as it does in the apply."""
    import server.memory.store as memory_repo
    from server.memory.app import curation
    from server.memory.domain.redaction_lineage import RecordStamp, Version

    key = ("o", "n", "a", "u1", "-", "k")
    head = SimpleNamespace(version=20, redacted_at=None)
    asked: list[Any] = []

    async def heads(keys: list[Any], **_: Any) -> dict[Any, Any]:
        return {key: head}

    async def taken(k: Any, sha: str, h: Any, carried: Any) -> set[tuple[str, int]]:
        asked.append((k, sha, h, carried))
        return {("s1", 3)}

    async def records(k: Any, schemas: Any, **_: Any) -> list[RecordStamp]:
        return [
            RecordStamp(r, at, _decision(o), "decision")
            for r, at, o in (("r1", 11, "A"), ("r2", 12, "A"), ("r3", 21, "C"))
        ]

    async def versions(k: Any, ids: Any, **_: Any) -> list[Version]:
        return [Version(10, _decision_sha("A")), Version(20, _decision_sha("C"))]

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(curation, "carried_shared_taken", taken)
    monkeypatch.setattr(memory_repo, "kind_records", records)
    monkeypatch.setattr(memory_repo, "key_versions", versions)
    carried = [("s1", 3, 5), ("s2", 1, 0)]
    run = SimpleNamespace(ch=None, shared={key: carried}, taken=set())
    entry = _redaction(AFTER) | {"version": 10, "record_schemas": ["decision"]}
    entry |= {"head_records": ["r2"], "sha": _decision_sha("A")}
    asyncio.run(restore_carry._call_takes(run, entry, {"head": False}))  # type: ignore[arg-type]
    assert asked == [(key, _decision_sha("A"), head, carried)]
    assert run.taken == {("shared copy", "o", "n", "s1", "3"), ("record", *key, "r1")}


def test_the_shared_copies_the_store_scrubbed_are_taken_once_a_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy lacks v4 and v5 of k, of two texts, and each entry names the shared copy
    the store scrubbed: the first entry's scrub takes it, in the dry run as in the apply,
    and the second's leaves it, so each finds what the other would. Both keep the store's
    bound of it: the second finds it scrubbed in the copy once the first took it."""
    import server.memory.store as memory_repo

    async def none(*_: Any, **__: Any) -> int:
        return 0

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND (memory_id, version) IN", [])))
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, none)
    entry = _redaction(AFTER) | {"shared": [["s1", 3, 5]]}
    path = _record(tmp_path, entry, entry | {"version": 5, "sha": "d" * 64})
    for apply in (False, True):
        copy.absent.clear()
        assert _run(path, apply=apply, ch=copy.ch) == 0
        assert [f["shared_carried"] for *_, f in copy.absent] == [[("s1", 3, 5)], []]
        assert [f["shared_bounds"] for *_, f in copy.absent] == [[("s1", 3, 5)]] * 2


def test_a_held_version_s_call_bounds_a_copy_an_earlier_entry_took_as_the_store_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy lacks v4 of k and holds v5. v4's scrub takes the shared copy the store
    scrubbed, in the dry run as in the apply; the apply's redaction call of v5 takes none,
    and still bounds the copy, which it finds scrubbed, by the store's next shared
    version."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0}
            for m, v in params["pairs"]
            if v == 5
        ]

    async def none(*_: Any, **__: Any) -> int:
        return 0

    calls: list[dict[str, Any]] = []

    async def redact(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(redacted=True, refused_head=False, redacted_at=None), ()

    ch = RecordingCH().on("FROM loom.memory FINAL", []).on("FROM loom.audit_log", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    monkeypatch.setattr(curation, "redact_version_with_copies", redact)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, none)
    entry = _redaction(AFTER) | {"shared": [["s1", 3, 5]]}
    path = _record(tmp_path, entry, _redaction(AFTER) | {"version": 5, "sha": "d" * 64})
    for apply in (False, True):
        copy.absent.clear()
        assert _run(path, apply=apply, ch=copy.ch) == 0
        assert [f["shared_carried"] for *_, f in copy.absent] == [[("s1", 3, 5)]]
    (call,) = calls
    assert (call["shared_carried"], call["shared_bounds"]) == ([], [("s1", 3, 5)])


def test_a_held_version_s_redaction_row_names_the_shared_copies_the_record_carried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A backup that copied the shared tables before the version's promotion holds no row
    of the shared copy, which the store's redaction scrubbed: the apply's `memory.redact`
    row of a version the copy holds names the copies the record carried for its key, with
    the key they were promoted from, so an export of the copy carries them to another
    restore (`_scrubbed_shared`). A key the record names none of gets neither."""
    ch = RecordingCH().on("FROM loom.memory FINAL", []).on("FROM loom.audit_log", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", _versions(None))))
    entry = _redaction(AFTER) | {"shared": [["s1", 3, 5]]}
    for line, named in ((entry, True), (_redaction(AFTER), False)):
        copy.audits.clear()
        assert _run(_record(tmp_path, line), apply=True, ch=copy.ch) == 0
        ((op, row),) = [a for a in copy.audits if a[0] == "memory.redact"]
        subject = row["subject"]
        if named:
            assert subject["shared_source"] == "o/n/a/u1/-/k"
            assert subject["shared"] == [["s1", 3, 5]]
        else:
            assert "shared_source" not in subject and "shared" not in subject


def test_a_record_of_an_applied_copy_bounds_the_change_requests_by_the_store_s_redaction(
    tmp_path: Path,
) -> None:
    """An apply's `memory.redact` row names when the record's last redaction of the key
    ended, earlier than the row itself: an export of the copy carries that time, and an
    apply of that record bounds the key's change requests by it rather than by the row's.
    The store's own row names none, and its end bounds them."""
    store = "2000-01-01T00:00:02+00:00"
    ch = _store(redactions=[{"asked_through": store}])
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    entries = [json.loads(line) for line in out.read_text().splitlines()[1:-1]]
    (redaction,) = [e for e in entries if e["kind"] == "redaction"]
    assert (redaction["asked_through"], redaction["ended_at"]) == (
        store,
        "2000-01-01T00:00:03+00:00",
    )
    key = restore_carry._entry_key(redaction)
    carried = restore_carry._key_carries(out)["asked_through"]
    assert carried == {key: datetime(2000, 1, 1, 0, 0, 2)}
    plain = tmp_path / "store.jsonl"
    assert asyncio.run(restore_carry.export(_store(), plain)) == 0
    assert restore_carry._key_carries(plain)["asked_through"] == {
        key: datetime(2000, 1, 1, 0, 0, 3)
    }


def test_the_export_reads_the_shared_copies_an_apply_s_redaction_row_names() -> None:
    """The shared copies an apply's `memory.redact` row of a held version names are the
    scrubbed ones of their source, beside those the copy's shared tables hold scrubbed: a
    copy whose shared tables a backup copied before the promotion holds no row of them."""
    store = RecordingCH()
    store.on("AS next_shared_version", [])
    store.on("AND startsWith(source_trace, {carried:String})", [])
    named = {"namespace": "n", "source": "o/n/a/u1/-/k", "shared": '[["s1", 3, 5]]'}
    store.on("JSONExtractString(subject, 'shared_source') AS source", [named])
    store.on("AS versions FROM (", [])  # the copy's shared tables hold none of s1
    got = asyncio.run(restore_carry._scrubbed_shared(store, "o"))
    assert got == {("n", "o/n/a/u1/-/k"): [["s1", 3, 5]]}


def test_a_carried_shared_copy_is_bounded_by_the_earliest_successor_the_copy_knows() -> None:
    """A record names a shared copy the store's redaction scrubbed with the store's next
    shared version then, 0 for none: a later promotion of fresh text at the same key, in
    the copy since, is a successor too. The bound is the earliest one known, of the
    record's, the copy's shared history beside the scrubbed copy, and a later version of
    the copy's key where the copy holds no row of the scrubbed one: a carried 0 never
    reaches past one."""
    from server.memory.domain.delete_marks import CarriedRedaction, restore_carry_redaction_trace

    def trace(*shared: tuple[str, int, int]) -> str:
        return restore_carry_redaction_trace(_iso(NOW), CarriedRedaction((), shared))

    def kept(source_key: str, *shared: tuple[str, int, int]) -> dict[str, Any]:
        who = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
        return who | {"memory_key": source_key, "source_trace": trace(*shared)}

    store = RecordingCH()
    # The copy holds s1's scrubbed v3 with a later v8 beside it, and of s2 only a v9.
    store.on(
        "AS next_shared_version",
        [
            {
                "namespace": "n",
                "memory_key": "s1",
                "version": 3,
                "next_shared_version": 8,
                "promoted_from": ["o/n/a/u1/-/k"],
            }
        ],
    )
    store.on(
        "AND startsWith(source_trace, {carried:String})",
        [kept("k", ("s1", 3, 0), ("s2", 4, 0), ("s3", 2, 6)), kept("j", ("s2", 4, 12))],
    )
    store.on("JSONExtractString(subject, 'shared_source') AS source", [])
    held = [{"namespace": "n", "memory_key": "s2", "versions": [9]}]
    store.on("AS versions FROM (", held + [{"namespace": "n", "memory_key": "s3", "versions": []}])
    got = asyncio.run(restore_carry._scrubbed_shared(store, "o"))
    assert got == {
        ("n", "o/n/a/u1/-/k"): [["s1", 3, 8], ["s2", 4, 9], ["s3", 2, 6]],
        ("n", "o/n/a/u1/-/j"): [["s2", 4, 9]],
    }


def test_a_redaction_of_a_decision_s_version_the_copy_lacks_deletes_the_records_it_ties(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The copy holds no row of the decision's v4, and three records of its key: r1 first
    stamped at 5, between v4 and v6 in the store's history the entry carries, r2 at 7,
    v6's, and r3 at 5, which the store still holds. The apply deletes r1 alone, and moves
    the namespace's record mark, or in a dry run counts it; a later entry of the key, v5,
    finds r1 taken, and a second apply finds nothing left."""
    import server.memory.store as memory_repo
    from server.core import namespace_write_marks
    from server.memory.domain.redaction_lineage import RecordStamp

    stamped = ((1, 5, "A"), (2, 7, "B"), (3, 5, "A"))
    held = [RecordStamp(f"r{i}", at, _decision(o), "decision") for i, at, o in stamped]
    purged: list[tuple[Any, ...]] = []
    bumped: list[tuple[str, str, str]] = []

    async def records(key: Any, schemas: Any, **_: Any) -> list[RecordStamp]:
        assert key == ("o", "n", "a", "u1", "-", "k") and list(schemas) == ["decision"]
        return list(held)

    async def purge(org: str, ns: str, key: str, ids: Any, schemas: Any, **_: Any) -> None:
        purged.append((org, ns, key, list(ids), list(schemas)))
        held[:] = [r for r in held if r.record_id not in ids]

    async def bump(org: str, ns: str, kind: str, **_: Any) -> None:
        bumped.append((org, ns, kind))

    async def none(*_: Any, **__: Any) -> int:
        return 0

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND (memory_id, version) IN", [])))
    monkeypatch.setattr(memory_repo, "kind_records", records)
    monkeypatch.setattr(memory_repo, "purge_kind_records", purge)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, none)
    kind = {"record_schemas": ["decision"], "head_records": ["r3"]}
    entry = _redaction(AFTER) | kind | {"sha": _decision_sha("A")}
    # The key's history, on the key's first entry in the record.
    history = [[4, _decision_sha("A"), False, True], [6, _decision_sha("B"), False, False]]
    path = _record(tmp_path, entry | {"key_history": history}, entry | {"version": 5})
    only = "only the rows its key and text select: the copy does not hold the version"
    for apply, first in ((False, "would issue"), (True, "issued"), (True, "")):
        assert _run(path, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        kept = f"{'issued' if apply else 'would issue'}, {restore_carry._ROW_ONLY}\n"
        shown = f"{first}, {only}\n" if first else kept
        assert f"v4 at {_iso(AFTER)}: {shown}" in out and f"v5 at {_iso(AFTER)}: {kept}" in out
    assert purged == [("o", "n", "k", ["r1"], ["decision"])]
    assert bumped == [("o", "n", "record")]
    assert [r.record_id for r in held] == ["r2", "r3"]


@pytest.mark.parametrize("apply", [False, True])
def test_a_run_refuses_while_the_code_registry_is_unread(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    apply: bool,
) -> None:
    """An erasure checks the code registry, and so does a redaction of a version the copy
    lacks, whose key's live code links it judges: neither the apply nor its dry run starts
    while the registry cannot be read."""
    from server.code.app.index import repo_registry

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND (memory_id, version) IN", [])))

    async def unread(ch: Any = None) -> bool:
        return False

    monkeypatch.setattr(repo_registry, "read_registry", unread)
    assert _run(_record(tmp_path, _redaction(AFTER)), apply=apply, ch=copy.ch) == 2
    assert repo_registry.REGISTRY_UNREAD_MESSAGE in capsys.readouterr().err
    assert copy.absent == [] and copy.issued == []


def test_an_answer_two_keys_share_is_counted_once_for_versions_the_copy_lacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The copy holds neither v4 of key a nor v6 of key b, two versions of other memories
    the store redacted, and one cached answer whose window names both. a's entry deletes
    it, or in a dry run counts it; b's entry then finds none, in the dry run as in the
    apply."""
    import server.memory.store as memory_repo

    windows = [{"a", "b"}]  # the copy's cached answers
    deletes = ("delete_code_answers_by_key", "delete_ask_precedents_by_key")

    async def answers(
        org: str, memory_key: str, *, apply: bool, besides: Sequence[str] = (), **_: Any
    ) -> int:
        hit = [w for w in windows if memory_key in w and not w & set(besides)]
        if apply:
            windows[:] = [w for w in windows if w not in hit]
        return len(hit)

    async def none(org: str, memory_key: str, **_: Any) -> int:
        return 0

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND (memory_id, version) IN", [])))
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", answers)
    for name in deletes:
        monkeypatch.setattr(memory_repo, name, none)
    other = {"memory_id": "00000000-0000-0000-0000-0000000000b2", "version": 6, "memory_key": "b"}
    path = _record(tmp_path, _redaction(AFTER) | {"memory_key": "a"}, _redaction(AFTER) | other)
    only = "only the rows its key and text select: the copy does not hold the version"
    a, b = f"v4 at {_iso(AFTER)}: ", f"v6 at {_iso(AFTER)}: "
    for apply, status in ((False, "would issue"), (True, "issued")):
        assert _run(path, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        kept = f"{status}, {restore_carry._ROW_ONLY}\n"
        assert f"{a}{status}, {only}\n" in out and f"{b}{kept}" in out, out
        assert windows == ([] if apply else [{"a", "b"}])


@pytest.mark.parametrize("first", ["beside", "redacted"])
def test_a_key_s_caches_an_earlier_entry_takes_leave_none_for_a_version_the_copy_lacks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    first: str,
) -> None:
    """The copy holds v4 of a key and not v5, a copy of its text the same redaction
    marked. v4's entry deletes the key's cached answers and precedents: beside a head
    whose value the store's head serves, or in its redaction call, which also scrubs what
    the key and the text select. v5's entry then finds none of those, in the dry run as in
    the apply; beside the head it still scrubs what the key and the text select."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0}
            for m, v in params["pairs"]
            if v == 4
        ]

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if first != "beside":
            return []
        row = {"served": '"text"', **_NOTHING_BESIDE}
        return [{"mid": m, "version": v, **row} for m, v in params["pairs"] if v == 4]

    ch = RecordingCH().on("FROM loom.memory FINAL", heads)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    target = SimpleNamespace(
        memory_id=_redaction(AFTER)["memory_id"],
        namespace="n",
        redacted_at=None,
        **_KEY,
        memory_type="semantic",
        tags=[],
    )

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return target

    async def redact(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(redacted=True, refused_head=False, redacted_at=None), ()

    held = {"delete_llm_response_cache_by_key": 1, "delete_ask_precedents_by_key": 1}
    held["delete_code_answers_by_key"] = 0
    asked: list[str] = []

    def deleting(name: str) -> Any:
        async def delete(org: str, memory_key: str, *, apply: bool = True, **_: Any) -> int:
            asked.append(name)
            n = held[name]
            if apply:
                held[name] = 0
            return n

        return delete

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(curation, "redact_version_with_copies", redact)
    for name in list(held):
        monkeypatch.setattr(memory_repo, name, deleting(name))
    keeps = int(first == "beside")
    entries = [_redaction(AFTER) | {"head_keeps": keeps, "version": v} for v in (4, 5)]
    path = _record(tmp_path, *entries)
    status = "issued, its value kept, which the store's head still serves" if keeps else "issued"
    skipped = f"v5 at {_iso(AFTER)}: {{}}, {restore_carry._ROW_ONLY}\n"
    # The redaction call deletes the key's caches itself, as `memory.redact` does.
    reads = 3 if keeps else 0
    assert _run(path, apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    would = status.replace("issued", "would issue", 1)
    assert f"v4 at {_iso(AFTER)}: {would}\n" in out and skipped.format("would issue") in out
    assert len(asked) == reads
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: {status}\n" in out and skipped.format("issued") in out
    # The apply counts them first, so a run that finds none writes no record, then deletes.
    assert len(asked) == reads * 3
    flags = {"derived": True, "shared": True, "suggestions": True}
    called = [(f["apply"], {k: f[k] for k in flags}) for *_, f in copy.absent]
    assert called == ([(False, flags), (True, flags)] if keeps else [])


def test_a_dry_run_lists_the_copies_a_redaction_scrubs_with_its_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A redaction scrubs its version's copies on the key in the same call, under its
    time, and the record holds each as its own entry."""
    copy = _Copy(monkeypatch, _copy())
    named = _redaction(AFTER)
    copied = named | {"version": 5}
    assert _run(_record(tmp_path, named, copied), apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: would issue" in out
    assert f"v5 at {_iso(AFTER)}: {restore_carry.SCRUBBED_WITH}" in out


def test_a_copy_of_another_deployment_is_applied_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A copy taken before its deployment recorded an id records none, or another once a
    start records one."""
    copy = _Copy(monkeypatch, _copy(_authority(RecordingCH(), deployment="d-new")))
    copy.heads = {"k1": _head(1)}
    path = _record(tmp_path, _delete(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 2
    err = capsys.readouterr().err
    assert "this store records 'd-new'" in err and "--other-deployment" in err
    assert copy.issued == []
    rc = asyncio.run(
        restore_carry.apply_record(
            path, POINT, backup_end=POINT, apply=True, ch=copy.ch, other_deployment=True
        )
    )
    assert rc == 0 and copy.names() == ["memory.delete"]


def test_a_carried_erasure_with_a_later_checkpoint_in_the_copy_is_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The point is earlier than the backup's start, the backup ran with the saga, or the
    store is not a restored copy. A checkpoint later than the backup's end, past the
    clocks' skew, is in no copy of that backup: the apply refuses it even when asked to
    run past later checkpoints."""
    later = (POINT + timedelta(minutes=3)).replace(tzinfo=None)
    entry = _erasure(AFTER)
    ch = RecordingCH().on("max(last_checkpoint_at)", [{"erasure_id": entry["id"], "at": later}])
    copy = _Copy(monkeypatch, _copy(ch))
    # Run again, the erasure would delete what its user wrote after it: the apply and its
    # dry run refuse unless the backup copied the ledger after the saga's later steps.
    end = POINT + timedelta(minutes=5)
    assert _run(_record(tmp_path, entry), apply=False, ch=copy.ch, backup_end=end) == 2
    captured = capsys.readouterr()
    assert f"checkpoint of erasure {entry['id']} at {_iso(POINT + timedelta(minutes=3))}" in (
        captured.out
    )
    assert "at or before the backup's end time and the clocks' skew after it" in captured.err
    (read, *_) = copy.ch.statements("max(last_checkpoint_at)")
    assert read.params["ids"] == [entry["id"]] and read.params["point"] == POINT.replace(
        tzinfo=None
    )
    assert read.params["actor"] == f"process:cli:restore-carry/{_iso(NOW)}"
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch, backup_end=end) == 2
    assert "pass --checkpoints-after-point" in capsys.readouterr().err
    assert copy.issued == []

    def applied(end: datetime) -> int:
        return asyncio.run(
            restore_carry.apply_record(
                _record(tmp_path, entry),
                POINT,
                backup_end=end,
                apply=True,
                ch=copy.ch,
                checkpoints_after_point=True,
            )
        )

    # The skew past the end's second, which the backup's own end may follow by a second.
    assert applied(POINT + timedelta(minutes=3, seconds=-CLOCK_MARGIN_S - 1)) == 2
    captured = capsys.readouterr()
    assert f"{_iso(POINT + timedelta(minutes=3))}, after --backup-end" in captured.out
    assert "later than --backup-end, which no copy of that backup holds" in captured.err
    assert copy.issued == []
    assert applied(POINT + timedelta(minutes=3, seconds=-CLOCK_MARGIN_S)) == 0
    assert copy.names() == ["erasure"]


def test_an_erasure_an_earlier_apply_completed_is_skipped_past_the_live_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The live ledger leaves out a request older than its window, the rows an earlier
    apply wrote for it too: its own completed row is read whatever the request's age."""
    ch = RecordingCH().on("SELECT 1 AS hit FROM loom.erasure_requests", [{"hit": 1}])
    copy = _Copy(monkeypatch, _copy(ch))
    entry = _erasure(AFTER)
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert copy.issued == []
    assert ": skipped: completed in the copy by an earlier apply" in capsys.readouterr().out
    (read,) = copy.ch.statements("SELECT 1 AS hit FROM loom.erasure_requests")
    assert read.params == {
        "id": entry["id"],
        "org": "o",
        "actor": f"process:cli:restore-carry/{_iso(NOW)}",
    }


def test_a_batch_of_deletes_reads_the_copy_once_under_sequential_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A store's history of deletes is read against the copy a batch at a time, each
    read seeing the writes before it; a second delete of a key in one batch reads the
    tombstone the first wrote."""
    import server.memory.store as memory_repo
    from server.core.ch import sequential_reads_active
    from server.core.naming import is_shadow

    copy = _Copy(monkeypatch, _copy())
    reads: list[tuple[int, bool]] = []
    head = _head(1)

    async def heads(keys: list[tuple[str, ...]], **kwargs: Any) -> dict[tuple[str, ...], Any]:
        reads.append((len(keys), sequential_reads_active() and kwargs["sequential"]))
        return {k: head for k in keys if not is_shadow(k[1])}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _delete(AFTER, "k1", 20))
    assert _run(path, apply=True, ch=copy.ch) == 0
    # Each entry's key, and once the key under its derived shadow (`_other_name`).
    assert reads == [(3, True)]
    assert copy.names() == ["memory.delete"]
    out = capsys.readouterr().out
    assert "v10 at " in out and out.count(": issued") == 1
    assert "v20 at " in out and "skipped: deleted in the copy" in out


def test_a_read_that_fails_fails_its_batch_and_the_rest_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import server.memory.store as memory_repo

    copy = _Copy(monkeypatch, _copy())

    async def unread(keys: list[tuple[str, ...]], **_: Any) -> Any:
        raise RuntimeError(f"no answer: {SECRET}")

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", unread)
    path = _record(tmp_path, _delete(AFTER, "k1"), _delete(AFTER, "k2"), _revoke(AFTER))
    assert _run(path, apply=True, ch=copy.ch) == 1
    assert copy.names() == ["grants.revoke"]
    captured = capsys.readouterr()
    assert captured.out.count(": failed: RuntimeError") == 2 and "2 entries failed" in captured.err
    assert SECRET not in captured.out + captured.err


def test_a_dry_run_lists_a_second_delete_of_a_key_as_the_apply_would(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _delete(AFTER, "k1", 20))
    assert _run(path, apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert out.count(": would issue") == 1 and "v20 at " in out
    assert "skipped: deleted in the copy" in out


def test_the_export_refuses_while_a_worker_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A removal made between the export and the stop would be lost with the restore. A
    server with its workers off reports no pass: its heartbeat refuses the export."""
    ch = RecordingCH().on("FROM loom.worker_status", [{"n": 1}]).on("last_stopped = 0", [])
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(ch, out)) == 2
    assert not out.exists() and "a worker reported a pass" in capsys.readouterr().err
    beats = [{"label": "blue", "instance_id": "i-1"}, {"label": "", "instance_id": "i-2"}]
    ch = RecordingCH().on("FROM loom.worker_status", [{"n": 0}]).on("last_stopped = 0", beats)
    assert asyncio.run(restore_carry.export(ch, out)) == 2
    err = capsys.readouterr().err
    assert not out.exists() and "these processes beat within the live window: blue, i-2" in err
    (read,) = ch.statements("last_stopped = 0")
    assert read.params["all_deployments"] is True


def test_a_point_later_than_the_backup_is_refused_when_the_copy_lacks_an_erasure_it_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An erasure that completed well before the point is in a copy of a backup that
    started at it; one the copy holds no completed row of means the backup started
    earlier, and skipped it would serve its scope again."""
    copy = _Copy(
        monkeypatch, _copy(RecordingCH().on("IN {ids:Array(UUID)} AND status = 'completed'", []))
    )
    entry = _erasure(BEFORE)
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 2
    err = capsys.readouterr().err
    assert "no completed ledger row of erasures that completed before" in err
    assert entry["id"] in err and "Check --point against the backup's own record" in err
    assert "or the copy lost their ledger rows" in err
    assert copy.issued == []


def test_the_export_carries_the_session_erasures_the_ledger_no_longer_holds(
    tmp_path: Path,
) -> None:
    """The ledger keeps a session saga's rows for a reader 6 days; its completion's audit
    row stays, and a rerun writes another under its id. The row names the request's
    time and its census's; one an older build wrote names neither, and its first
    receipt's time bounds the request's."""
    scope = json.dumps({"namespace": "n", "session_id": "s1"})
    first, done = "2000-01-01T00:00:01Z", "2000-01-01T00:00:05Z"
    asked = "1999-12-28T09:00:00+00:00"  # a saga resumed days after its request
    verified = "2000-01-01T00:00:03.250000+00:00"

    def row(
        erasure_id: str, org: str, value: str, requester: str, at: str, census: str = verified
    ) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "org": org,
            "scope_value": value,
            "requester": requester,
            "requested_at": at,
            "first_at": first,
            "completed_at": done,
            "verified_at": census,
            "run_from": None,
        }

    sessions = [
        # With the start of the run its receipt names, as a `DateTime64(6, 'UTC')` streams.
        row("e-s", "o", scope, "u1", asked) | {"run_from": "2000-01-01 00:00:02.000000"},
        row("e-1", "o", "u1", "ops", asked),
        row("e-x", "x", scope, "u9", asked),
        row("e-t", "o", scope, "u2", "", ""),
    ]
    out = tmp_path / "carry.jsonl"
    ch = _store(sessions=sessions)
    assert asyncio.run(restore_carry.export(ch, out, orgs={"o"})) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    header = lines[0]
    erasures = [e for e in lines[1:] if e["kind"] == "erasure"]
    # The ledger's, then the audit's.
    assert [e["id"] for e in erasures] == ["e-1", "e-s", "e-t"]
    (older,) = [e for e in erasures if e["id"] == "e-t"]
    assert older["requested_at"] == "2000-01-01T00:00:01+00:00"
    assert older["at"] == "2000-01-01T00:00:05+00:00"
    assert older["verified_at"] == ""
    (session,) = [e for e in erasures if e["id"] == "e-s"]
    assert session == {
        "kind": "erasure",
        "at": "2000-01-01T00:00:05+00:00",
        "id": "e-s",
        "org": "o",
        "scope_type": "session",
        "scope_value": scope,
        "purge": True,
        "requester": "u1",
        "urgency": "normal",
        "mirror_marked": False,
        "requested_at": asked,
        "verified_at": verified,
        "run_from": "2000-01-01T00:00:02+00:00",
    }
    assert older["run_from"] == ""
    # Whatever their age, streamed: the audit log keeps them for good at its default
    # retention, and a read of all of it has no time limit.
    (read,) = ch.statements("AS run_from")
    assert read.kind == "raw_stream"
    assert "JSONExtractString(c.subject, 'scope_type') = 'session'" in read.sql
    assert "ts >=" not in read.sql
    # From the first pass's proof of the TTL, and a saga's 7 days.
    assert datetime.fromisoformat(header["sessions_from"]) == PROVED + timedelta(days=7)


def test_the_export_carries_the_census_time_of_a_session_erasure_the_ledger_holds(
    tmp_path: Path,
) -> None:
    """Read from its receipts, as one the ledger no longer holds: once the ledger's parts
    merge it keeps one row of a saga, which a run the recovery worker took over may have
    written last. So is its time when its last receipt is later than the ledger's
    completion: with a receipt that names no census, the last receipt bounds the last
    run's deletes. One with no receipt names none, and neither does any other scope's. One
    the ledger no longer holds is requested at the earliest time a receipt names, or at
    its first receipt's when that is earlier: an older build's receipt names none."""
    scope = json.dumps({"namespace": "n", "session_id": "s1"})

    def row(erasure_id: str, verified: str | None) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "org": "o",
            "scope_type": "session",
            "scope_value": scope,
            "purge": True,
            "requester": "u1",
            "urgency": "normal",
            "mirror_marked": False,
            "requested_at": "1999-12-31T23:59:10Z",
            "status": "completed",
            "completed_at": "2000-01-01T00:00:00Z",
            "verified_at": verified,
        }

    out = tmp_path / "carry.jsonl"
    receipt = {"id": "e-s", "org": "o", "scope_value": scope, "requester": "u1"}
    receipt |= {"requested_at": None, "first_at": "2000-01-01 00:00:00.000"}
    receipt |= {"completed_at": "2000-01-01 00:00:00.000", "run_from": None}
    # As `FORMAT JSONEachRow` streams a `DateTime64(6, 'UTC')`; the ledger row's is stale.
    receipt |= {"verified_at": "1999-12-31 23:59:58.125000"}
    ledger = [row("e-s", "1999-12-31 23:00:00"), row("e-u", "1999-12-31 23:59:00")]
    ledger.append(row("e-m", None))
    older = receipt | {"id": "e-o", "first_at": "1999-12-31 23:50:00.000", "verified_at": None}
    named = older | {"id": "e-n", "requested_at": "1999-12-31 23:40:00.000000"}
    # An older build's receipt, then an apply's, which names the apply's time.
    applied = older | {"id": "e-a", "requested_at": "1999-12-31 23:55:00.000000"}
    # An older build's receipt, then a later run's after the ledger's completed row, whose
    # census the read leaves out with the older one's missing.
    mixed = older | {"id": "e-m", "completed_at": "2000-01-01 00:10:00.000"}
    ch = _store(ledger=ledger, sessions=[receipt, older, named, applied, mixed])
    assert asyncio.run(restore_carry.export(ch, out, orgs={"o"})) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()[1:]]
    erasures = {e["id"]: e for e in lines if e["kind"] == "erasure"}
    assert erasures["e-s"]["verified_at"] == "1999-12-31T23:59:58.125000+00:00"
    assert erasures["e-o"]["requested_at"] == "1999-12-31T23:50:00+00:00"
    assert erasures["e-n"]["requested_at"] == "1999-12-31T23:40:00+00:00"
    assert erasures["e-a"]["requested_at"] == "1999-12-31T23:50:00+00:00"
    assert erasures["e-o"]["at"] == "2000-01-01T00:00:00+00:00"
    assert erasures["e-s"]["at"] == "2000-01-01T00:00:00+00:00"
    assert (erasures["e-m"]["at"], erasures["e-m"]["verified_at"]) == (
        "2000-01-01T00:10:00+00:00",
        "",
    )
    assert erasures["e-u"]["verified_at"] == ""
    assert "verified_at" not in erasures["e-1"]


def test_the_export_carries_a_head_an_earlier_apply_kept_with_what_it_cleared(
    tmp_path: Path,
) -> None:
    """An apply that kept a copy's head and cleared what it held beside the value wrote no
    mark, only its `memory.redact` row: the export of that copy carries the head as a
    redaction of its version whose store's head is itself, with its own digests, so a
    later restore of an older backup clears them again. Its reason, which the row holds
    as a digest, reads `restore-carry`; its actor is kept. It names the typed records the
    store holds of the key, read under the head's key once the heads are read."""
    kept = {
        "namespace": "n",
        "memory_id": str(uuid.UUID(int=7)),
        "version": 4,
        **_KEY,
        "redaction_reason": "restore-carry|human:erin",
        "redacted_at": "2000-01-02 00:00:00.000",
        "sha": "c" * 64,
        "head_served": '"approved"',
        "head_quotes": "d" * 64,
        "head_terms": "f" * 64,
    }
    out = tmp_path / "carry.jsonl"
    record = {"first_version": 4, "fields": "{}", "schema": "decision"}
    records = [{"rid": str(uuid.UUID(int=i)), **record} for i in (9, 8)]
    ch = _store(kept=[kept], records=records)
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    entries = [json.loads(line) for line in out.read_text().splitlines()[1:-1]]
    (stored, carried) = [e for e in entries if e["kind"] == "redaction"]
    assert carried == {
        "kind": "redaction",
        "at": "2000-01-02T00:00:00+00:00",
        "org": "o",
        "namespace": "n",
        "memory_id": str(uuid.UUID(int=7)),
        "version": 4,
        **_KEY,
        "redaction_reason": "restore-carry|human:erin",
        "sha": "c" * 64,
        "head_keeps": 1,
        "head_value": "",
        "head_quotes": "d" * 64,
        "head_terms": "f" * 64,
        "ended_at": "2000-01-02T00:00:00+00:00",
        "head_records": [str(uuid.UUID(int=8)), str(uuid.UUID(int=9))],
    }
    # The key's shared copies, on its first entry, the store's redaction's.
    assert stored["shared"] == []
    (read,) = ch.statements("GROUP BY namespace, mid, v")
    assert read.params == {"org": "o", "reason": restore_carry.KEPT_REASON}
    # The store's redacted version and the kept head serve their value on one key: it is
    # read once, and each entry names its records.
    (asked,) = ch.statements("FROM loom.memory_record_versions")
    assert (asked.params["ns"], asked.params["key"], asked.params["agent"]) == ("n", "k", "a")
    assert asked.params["schemas"] == ["decision", "experiment", "hypothesis", "requirement"]
    assert stored["head_records"] == carried["head_records"]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_copy_s_version_read_takes_each_version_s_newest_row() -> None:
    """On clickhouse-local. A version written again without the mark, which serves its
    text again, reads unmarked, and one whose newest row holds the mark reads marked. One
    whose only row is the one an apply kept of a version its copy lacked reads `kept`;
    one another row of holds it too does not."""
    from server.memory.domain.delete_marks import (
        REDACTION_MARK,
        RESTORE_CARRY_TRACE,
        CarriedRedaction,
        restore_carry_redaction_trace,
    )
    from tests.unit import clickhouse_local

    s = "a" * 64
    text, marked = (
        _version_row("ns1", "k1", _M, 2, s, **cols)
        for cols in ({}, {"redacted_at": "2026-01-02 00:00:00"})
    )
    trace = restore_carry_redaction_trace(_iso(NOW), CarriedRedaction((), ()))
    kept = _version_row(
        "ns1", "k1", _M, 2, s, redacted_at="2026-01-02 00:00:00", source_trace=trace
    )
    other = _version_row("ns1", "k1", _M, 2, s, agent="b")
    marks = {"carried": RESTORE_CARRY_TRACE, "kept": REDACTION_MARK}
    params = {"org": "o", "pairs": [(_M, 2)], **marks}
    for rows, want, held in (
        ((marked, text), None, 0),
        ((text, marked), "2026-01-02 00:00:00", 0),
        ((kept,), "2026-01-02 00:00:00", 1),
        ((kept, other), "2026-01-02 00:00:00", 0),
    ):
        setup = [clickhouse_local.ddl("memory_versions")]
        setup += [_insert("memory_versions", r) for r in rows]
        (got,) = clickhouse_local.run(setup, restore_carry._COPY_VERSIONS, params)
        assert (got["version"], got["redacted_at"], got["kept"]) == (2, want, held)


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_kept_heads_read_names_the_versions_an_apply_s_row_names() -> None:
    """On clickhouse-local. A version an apply's `memory.redact` row names, unmarked, is
    read from its history row with its digests, which equal those the copy's heads read
    gives the same row, after a later write replaced it as the key's head too: a restore of
    the backup the apply wrote to holds that version as its head again, with what the apply
    cleared. One a caller's row names, a marked version and a tombstone are not, nor a row
    of another namespace of the memory id."""
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    s = "a" * 64
    versions = [
        _version_row("ns1", "k1", _M, 2, s, evidence="", entities=["alice"]),
        _version_row("ns1", "k3", _N, 3, s, evidence="a quote"),
        _version_row("ns1", "k4", _M, 4, s, redacted_at="2026-01-01 00:00:00"),
        _version_row("ns1", "k5", _M, 5, s, tombstoned_at="2026-01-01 00:00:00"),
    ]
    # The store wrote k1 again since the apply kept its version 2.
    later = _version_row("ns1", "k1", _M, 6, "b" * 64, evidence="a later quote")

    def audit(version: int, mid: str, carried: bool, ns: str = "ns1") -> str:
        subject = {"memory_id": mid, "version": version, "redacted_by": "human:erin"}
        subject |= {"restore_carry": True} if carried else {}
        row = {"ts": "2026-01-02 00:00:00.000", "event_type": "memory.redact", "org": "o"}
        row |= {"namespace": ns, "actor": "x", "subject": json.dumps(subject), "request_id": ""}
        return json.dumps(row)

    rows = [audit(2, _M, True), audit(3, _N, False), audit(4, _M, True), audit(5, _M, True)]
    rows.append(audit(3, _N, True, ns="ns2"))
    digests = {"quotes": redaction.QUOTES_DIGEST, "terms": redaction.TERMS_DIGEST}
    sql = restore_carry._KEPT_HEADS.format(served=SERVED_VALUE, **digests)
    params = {"org": "o", "reason": restore_carry.KEPT_REASON}
    base = [clickhouse_local.ddl(t) for t in ("memory", "memory_versions", "audit_log")]
    base += [_insert("audit_log", r) for r in rows]
    kept = base + [_insert(t, r) for t in ("memory", "memory_versions") for r in versions]
    for setup in (kept, kept + [_insert(t, later) for t in ("memory", "memory_versions")]):
        (got,) = clickhouse_local.run(setup, sql, params)
        assert (int(got["version"]), got["redaction_reason"]) == (2, "restore-carry|human:erin")
        assert (got["sha"], json.loads(got["head_served"])) == (s, "text a")
    copy = restore_carry._COPY_HEADS.format(
        served=SERVED_VALUE,
        holds_quotes=redaction.HOLDS_QUOTES,
        holds_terms=redaction.HOLDS_TERMS,
        **digests,
    )
    (head,) = clickhouse_local.run(kept, copy, {"org": "o", "pairs": [(_M, 2)]})
    assert (got["head_quotes"], got["head_terms"]) == (head["quotes"], head["terms"])


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_kept_head_the_copy_held_without_its_history_row_is_kept_again_by_a_second_restore(
    tmp_path: Path,
) -> None:
    """On clickhouse-local, against the tables as schema.sql has them. A backup copied
    loom.memory before loom.memory_versions, so the copy holds k1's head, version 2,
    without its history row, and the kept-heads read names it by no row. The apply clears
    its quote and terms in place, then writes the row as the head holds it
    (`keep_history_row`), once. The next export names the head with the cleared digests,
    after a later write replaced it too, and a second restore of that backup, whose head
    holds the quote and the terms again, differs from both: the apply clears them again."""
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    s = "a" * 64
    backed_up = _version_row("ns1", "k1", _M, 2, s, evidence="a quote", entities=["alice"])
    subject = {"memory_id": _M, "version": 2, "redacted_by": "human:erin", "restore_carry": True}
    audit = {"ts": "2026-01-02 00:00:00.000", "event_type": "memory.redact", "org": "o"}
    audit |= {"namespace": "ns1", "actor": "x", "subject": json.dumps(subject), "request_id": ""}
    digests = {"quotes": redaction.QUOTES_DIGEST, "terms": redaction.TERMS_DIGEST}
    kept_sql = restore_carry._KEPT_HEADS.format(served=SERVED_VALUE, **digests)
    params = {"org": "o", "reason": restore_carry.KEPT_REASON}
    copy_heads = restore_carry._COPY_HEADS.format(
        served=SERVED_VALUE,
        holds_quotes=redaction.HOLDS_QUOTES,
        holds_terms=redaction.HOLDS_TERMS,
        **digests,
    )

    def restored(path: Path) -> clickhouse_local.KeptCH:
        ch = clickhouse_local.KeptCH(path, *(clickhouse_local.ddl(t) for t in _TABLES))
        ch.create(_insert("memory", backed_up), _insert("audit_log", json.dumps(audit)))
        return ch

    async def first_restore() -> tuple[list[Any], Any]:
        ch = restored(tmp_path / "first")
        assert await ch.query_all(kept_sql, params) == []
        key = ("o", "ns1", "a", "u", "-", "k1")
        await ch.execute(  # the apply's `scrub_beside_value` of the head's quote and terms
            "ALTER TABLE loom.memory UPDATE evidence = '', entities = [] "
            "WHERE memory_key = 'k1' SETTINGS mutations_sync = 2"
        )
        for _ in range(2):
            await redaction.keep_history_row(key, _M, 2, ch=ch)
        held = "SELECT count() AS n FROM loom.memory_versions WHERE memory_key = 'k1'"
        assert (await ch.query_one(held))["n"] == 1
        (cleared,) = await ch.query_all(copy_heads, {"org": "o", "pairs": [(_M, 2)]})
        later = _version_row("ns1", "k1", _M, 6, "b" * 64, evidence="a later quote")
        ch.create(*(_insert(t, later) for t in ("memory", "memory_versions")))
        return await ch.query_all(kept_sql, params), cleared

    (entry,), cleared = asyncio.run(first_restore())
    assert (int(entry["version"]), entry["sha"]) == (2, s)
    assert (entry["head_quotes"], entry["head_terms"]) == (cleared["quotes"], cleared["terms"])

    async def second_restore() -> Any:
        ch = restored(tmp_path / "second")
        (head,) = await ch.query_all(copy_heads, {"org": "o", "pairs": [(_M, 2)]})
        return head

    head = asyncio.run(second_restore())
    assert head["holds_quotes"] and head["quotes"] != entry["head_quotes"]
    assert head["holds_terms"] and head["terms"] != entry["head_terms"]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_history_rows_an_apply_keeps_are_written_once_in_their_memory_s_life(
    tmp_path: Path,
) -> None:
    """On clickhouse-local. The copy's history holds two lives of k1: memory _M, written in
    January and tombstoned by the store at version 2, and memory _N, written again in
    February at version 5. The tombstone an apply keeps for _N's delete is created with
    _N's first row, so the namespace's retention takes it with that life; one for _M's
    delete goes above the store's tombstone at 2, at 3. Another record's apply of the
    same delete, whose trace differs only in its export time, writes none beside it, and
    under a live head none goes at or above the head. The redacted row it keeps of a
    version is written once, in its memory's life too, or at the redaction's time when
    the copy holds no row of the memory."""
    from server.memory.domain.delete_marks import (
        RESTORE_CARRY_TRACE,
        WITHDRAW_VERSION_TRACE,
        Removed,
        restore_carry_trace,
    )
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
    from server.memory.store import redaction
    from tests.unit import clickhouse_local

    key = ("o", "ns1", "a", "u", "-", "k1")
    january, february = "2026-01-01 00:00:00", "2026-02-01 00:00:00"
    rows = [
        _version_row("ns1", "k1", _M, 1, "a" * 64, created_at=january),
        _version_row("ns1", "k1", _M, 2, "a" * 64, created_at=january, tombstoned_at=january),
        _version_row("ns1", "k1", _N, 5, "b" * 64, created_at=february),
    ]
    at = datetime(2026, 3, 1)
    read = (
        "SELECT memory_id, version, created_at, source_trace FROM loom.memory_versions "
        "WHERE memory_key = 'k1' AND startsWith(source_trace, 'restore-carry:') ORDER BY version"
    )

    def trace(exported: str, version: int) -> str:
        return restore_carry_trace(exported, version, None, 0, {"semantic": Removed(version, at)})

    read_back: list[dict[str, Any]] = []

    async def kept() -> list[Any]:
        tables = (clickhouse_local.ddl(t) for t in ("memory_versions", "memory_refusals"))
        ch = clickhouse_local.KeptCH(tmp_path, *tables)
        ch.create(*(_insert("memory_versions", r) for r in rows))
        for exported in ("2026-03-02T00:00:00+00:00", "2026-03-03T00:00:00+00:00"):
            for mid, version in ((_N, 6), (_M, 2)):
                await redaction.keep_history_tombstone(
                    key,
                    mid,
                    version,
                    memory_type="semantic",
                    actor="human:ana",
                    source_class="asserted",
                    expire_reason="",
                    at=at,
                    trace=trace(exported, version),
                    ch=ch,
                )
        # Under a live head at 9, the delete of 9 keeps nothing.
        assert not await redaction.keep_history_tombstone(
            key,
            _N,
            9,
            memory_type="semantic",
            actor="human:ana",
            source_class="asserted",
            expire_reason="",
            at=at,
            trace="t",
            below=9,
            ch=ch,
        )
        # A memory.delete_version of 20 that checked 10, under a head at 15 written after
        # the version it checked: its tombstone goes below the head, above 10, its trace
        # naming 20. A dry run reads that a version is free and writes nothing, and with
        # none free between the removed version and the head none is written.
        checked = restore_carry_trace(
            "2026-03-02T00:00:00+00:00", 20, 10, 0, {"semantic": Removed(20, at)}
        )
        for apply in (False, True):
            assert await redaction.keep_history_tombstone(
                key,
                _N,
                20,
                memory_type="semantic",
                actor="human:ana",
                source_class="asserted",
                expire_reason="",
                at=at,
                trace=checked,
                below=15,
                removed=10,
                apply=apply,
                ch=ch,
            )
        assert not await redaction.keep_history_tombstone(
            key,
            _N,
            20,
            memory_type="semantic",
            actor="human:ana",
            source_class="asserted",
            expire_reason="",
            at=at,
            trace=checked.replace("@20:10/", "@20:5/"),
            below=7,
            removed=5,
            ch=ch,
        )
        for _ in range(2):
            for mid, version in ((_N, 7), ("00000000-0000-0000-0000-00000000000f", 8)):
                await redaction.keep_history_redaction(
                    key,
                    mid,
                    version,
                    content_sha256="b" * 64,
                    at=at,
                    reason="leak|human:erin",
                    actor="human:ana",
                    source_class="asserted",
                    trace="restore-carry:2026-03-02T00:00:00+00:00@redaction//",
                    ch=ch,
                )
        # The export's read of the copy's deletes takes the one kept below the head.
        marks = {"org": "o", "sweep": SWEEP_REASON_PREFIX, "carried": RESTORE_CARRY_TRACE}
        marks["withdrawn"] = WITHDRAW_VERSION_TRACE
        for r in await ch.query_all(restore_carry._DELETES, marks):
            read_back.append(restore_carry._delete_entry("o", dict(r), True))
        return await ch.query_all(read)

    got = [(r["memory_id"], int(r["version"]), str(r["created_at"])) for r in asyncio.run(kept())]
    assert got == [
        (_M, 3, "2026-01-01 00:00:00"),
        (_N, 6, "2026-02-01 00:00:00"),
        (_N, 7, "2026-02-01 00:00:00"),
        ("00000000-0000-0000-0000-00000000000f", 8, "2026-03-01 00:00:00"),
        (_N, 14, "2026-02-01 00:00:00"),
    ]
    # It names the delete of v20 that checked v10, not its own version.
    assert (20, 10) in {(int(e["version"]), e["checked"]) for e in read_back}, read_back


_SHARED = ("shared", "shared_versions")  # the shared copies a redaction scrubbed
_TABLES = ("memory", "memory_versions", "audit_log", *_SHARED)


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_head_scrubbed_in_place_without_its_history_row_is_redacted_in_a_later_export(
    tmp_path: Path,
) -> None:
    """On clickhouse-local. The copy holds k1's head, version 4, marked by the apply's scrub
    in place, without its history row: the redactions read names it once the apply wrote
    that row (`keep_history_row`), after a later write replaced the head too, so the next
    record carries the redaction to a second restore of that backup."""
    from server.memory.domain.expire_reasons import (
        ANONYMIZED_REASON,
        ANONYMIZED_SHA,
        ANONYMIZED_VALUE,
    )
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    mark = {"redacted_at": "2026-01-02 00:00:00", "redaction_reason": "leak|human:erin"}
    scrubbed = _version_row("ns1", "k1", _M, 4, "a" * 64, **mark)
    sql = restore_carry._REDACTIONS.format(
        served=SERVED_VALUE,
        quotes=redaction.QUOTES_DIGEST,
        terms=redaction.TERMS_DIGEST,
        ends=restore_carry._REDACTION_ENDS,
    )
    params = {
        "org": "o",
        "anonymized": ANONYMIZED_REASON,
        "anonymized_sha": ANONYMIZED_SHA,
        "anonymized_value": json.dumps(ANONYMIZED_VALUE),
        "by_max": REDACTED_BY_MAX,
        "reason_max": REASON_MAX,
    }

    async def export() -> tuple[list[Any], list[Any]]:
        ch = clickhouse_local.KeptCH(tmp_path, *(clickhouse_local.ddl(t) for t in _TABLES))
        ch.create(_insert("memory", scrubbed))
        before = await ch.query_all(sql, params)
        await redaction.keep_history_row(("o", "ns1", "a", "u", "-", "k1"), _M, 4, ch=ch)
        later = _version_row("ns1", "k1", _M, 5, "b" * 64)
        ch.create(*(_insert(t, later) for t in ("memory", "memory_versions")))
        return before, await ch.query_all(sql, params)

    before, after = asyncio.run(export())
    assert before == []
    (got,) = after
    assert (int(got["version"]), got["redaction_reason"]) == (4, "leak|human:erin")


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_redactions_of_one_memory_in_one_second_each_keep_their_own_call() -> None:
    """On clickhouse-local. Two calls redact two versions of one memory in the same second,
    so their marks share a time: each version's entry names the end and the actor of its
    own call, whichever wrote its audit row first, and a copy a call scrubbed takes those
    of the call whose text it holds, its hash's when two calls hold the same. Calls whose
    actors both end the text are told apart so too, by the length of its reason each row
    keeps, and an actor or a reason cut to the mark's length is matched as cut. A version
    two calls named in the second holds the later one's mark and takes its row, and a copy
    the earlier one scrubbed, whose text is on no other version since, the earlier one's.
    Two calls that wrote one text, or whose rows say no length and both end it, leave its
    actor unset. A version whose own call stopped before its row takes none: not another
    key's, nor another version's of its own key though that call's actor ends its text
    too, or both hold one text on two values, nor one from before its mark."""
    from server.memory.domain.expire_reasons import (
        ANONYMIZED_REASON,
        ANONYMIZED_SHA,
        ANONYMIZED_VALUE,
    )
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    second = "2026-01-02 00:00:00"
    long = "svc:" + "x" * REDACTED_BY_MAX
    marked: list[str] = []
    calls: list[str] = []

    def version(key: str, mid: str, v: int, text: str, sha: str = "a") -> None:
        mark = {"redacted_at": second, "redaction_reason": text}
        stored = sha if sha == "0" else sha * 64
        marked.append(_version_row("ns1", key, mid, v, stored, **mark))

    def call(mid: str, v: int, by: str, ts: str, reason: str | None) -> None:
        subject: dict[str, Any] = {"memory_id": mid, "version": v, "redacted_by": by}
        if reason is not None:  # as `audit.input_subject` keeps it, an empty one as it is
            subject["reason"] = reason and {"chars": len(reason)}
        row = {"org": "o", "namespace": "ns1", "event_type": "memory.redact"}
        calls.append(json.dumps(row | {"ts": ts, "actor": "x", "subject": json.dumps(subject)}))

    ids = [str(uuid.UUID(int=n)) for n in range(1, 18)]
    # k1: the later call's row lands first, and each call scrubbed a copy.
    version("k1", ids[0], 1, "first|alice", "a")
    version("k1", ids[0], 2, "second|team|bob", "b")
    version("k1", ids[0], 3, "first|alice", "a")
    version("k1", ids[0], 4, "second|team|bob", "b")
    call(ids[0], 2, "team|bob", f"{second}.200", "second")
    call(ids[0], 1, "alice", f"{second}.900", "first")
    # k2: `bob` ends both texts, and one call's reason ends in what the other's actor opens.
    version("k2", ids[1], 1, "x|bob", "a")
    version("k2", ids[1], 2, "y|team|bob", "b")
    version("k2", ids[1], 3, "y|team|bob", "b")
    call(ids[1], 1, "bob", f"{second}.100", "x")
    call(ids[1], 2, "team|bob", f"{second}.500", "y")
    # k3: one text from two calls, told apart by the hash each scrubbed.
    version("k3", ids[2], 1, "leak|alice", "a")
    version("k3", ids[2], 2, "leak|alice", "b")
    version("k3", ids[2], 3, "leak|alice", "b")
    call(ids[2], 1, "alice", f"{second}.100", "leak")
    call(ids[2], 2, "alice", f"{second}.600", "leak")
    # k4: version 1, named by two calls, the later of which marked it again; each scrubbed
    # a copy of its text.
    version("k4", ids[3], 1, "late|team|bob")
    version("k4", ids[3], 2, "late|team|bob")
    version("k4", ids[3], 3, "early|bob")
    call(ids[3], 1, "bob", f"{second}.100", "early")
    call(ids[3], 1, "team|bob", f"{second}.700", "late")
    # k5: an actor longer than the mark keeps.
    version("k5", ids[4], 1, "a|alice")
    version("k5", ids[4], 2, f"b|{long[:REDACTED_BY_MAX]}")
    version("k5", ids[4], 3, f"b|{long[:REDACTED_BY_MAX]}")
    call(ids[4], 1, "alice", f"{second}.100", "a")
    call(ids[4], 2, "alice", f"{second}.150", "a")
    call(ids[4], 2, long, f"{second}.200", "b")
    # k6: no row of its own; k7: a row from before its mark.
    version("k6", ids[5], 1, "gone|alice")
    version("k7", ids[6], 1, "again|alice")
    call(ids[6], 1, "alice", "2026-01-01 23:59:59.900", "again")
    # k8: version 1's call stopped before its row, version 2's did not.
    version("k8", ids[7], 1, "first|team|bob", "a")
    version("k8", ids[7], 2, "second|bob", "b")
    call(ids[7], 2, "bob", f"{second}.300", "second")
    # k9: as k4, both calls by one actor. k10: the later call stopped before its row.
    version("k9", ids[8], 1, "late|alice")
    version("k9", ids[8], 2, "early|alice")
    call(ids[8], 1, "alice", f"{second}.100", "early")
    call(ids[8], 1, "alice", f"{second}.700", "late")
    version("k10", ids[9], 1, "late|bob")
    version("k10", ids[9], 2, "early|alice")
    call(ids[9], 1, "alice", f"{second}.100", "early")
    # k11 and k12: version 2 holds another value, and its call stopped before its row, with
    # the reason and actor of version 1's, or the actor alone of version 1's two. k13: a
    # placeholder hash names no value.
    version("k11", ids[10], 1, "leak|alice", "a")
    version("k11", ids[10], 2, "leak|alice", "b")
    call(ids[10], 1, "alice", f"{second}.100", "leak")
    version("k12", ids[11], 1, "late|alice", "a")
    version("k12", ids[11], 2, "leak|alice", "b")
    call(ids[11], 1, "alice", f"{second}.100", "early")
    call(ids[11], 1, "alice", f"{second}.700", "late")
    version("k13", ids[12], 1, "leak|alice", "a")
    version("k13", ids[12], 2, "leak|alice", "0")
    call(ids[12], 1, "alice", f"{second}.100", "leak")
    # k14: two calls wrote one text, `bob` for the reason `late|team`. k15: as k4, by rows
    # that say no length. k16: one separator in the text, whose reason and actor it splits.
    # k17: a reason longer than the mark keeps, and an empty one.
    version("k14", ids[13], 1, "late|team|bob")
    call(ids[13], 1, "bob", f"{second}.100", "late|team")
    call(ids[13], 1, "team|bob", f"{second}.700", "late")
    version("k15", ids[14], 1, "late|team|bob")
    call(ids[14], 1, "bob", f"{second}.100", None)
    call(ids[14], 1, "team|bob", f"{second}.700", None)
    version("k16", ids[15], 1, "leak|alice")
    call(ids[15], 1, "carol", f"{second}.100", "leak")
    call(ids[15], 1, "dave", f"{second}.200", "leak")
    version("k17", ids[16], 1, f"{'r' * REASON_MAX}|bob", "a")
    version("k17", ids[16], 2, "|bob", "b")
    call(ids[16], 1, "bob", f"{second}.100", "r" * (REASON_MAX + 9))
    call(ids[16], 2, "bob", f"{second}.200", "")

    sql = restore_carry._REDACTIONS.format(
        served=SERVED_VALUE,
        quotes=redaction.QUOTES_DIGEST,
        terms=redaction.TERMS_DIGEST,
        ends=restore_carry._REDACTION_ENDS,
    )
    params = {
        "org": "o",
        "anonymized": ANONYMIZED_REASON,
        "anonymized_sha": ANONYMIZED_SHA,
        "anonymized_value": json.dumps(ANONYMIZED_VALUE),
        "by_max": REDACTED_BY_MAX,
        "reason_max": REASON_MAX,
    }
    setup = [clickhouse_local.ddl(t) for t in ("memory", "memory_versions", "audit_log")]
    setup += [_insert("memory_versions", r) for r in marked]
    setup += [_insert("audit_log", r) for r in calls]
    found: dict[tuple[str, int], tuple[Any, ...]] = {}
    for r in clickhouse_local.run(setup, sql, params):
        entry, _ = restore_carry._redaction_entry("o", dict(r))
        at = (entry["memory_key"], int(entry["version"]))
        assert at not in found
        ended = entry["ended_at"][17:21]  # the seconds, to a tenth
        found[at] = (ended, *restore_carry._attribution(entry))
    assert found == {
        ("k1", 1): ("00.9", "first", "alice"),
        ("k1", 2): ("00.2", "second", "team|bob"),
        ("k1", 3): ("00.9", "first", "alice"),
        ("k1", 4): ("00.2", "second", "team|bob"),
        ("k2", 1): ("00.1", "x", "bob"),
        ("k2", 2): ("00.5", "y", "team|bob"),
        ("k2", 3): ("00.5", "y", "team|bob"),
        ("k3", 1): ("00.1", "leak", "alice"),
        ("k3", 2): ("00.6", "leak", "alice"),
        ("k3", 3): ("00.6", "leak", "alice"),
        ("k4", 1): ("00.7", "late", "team|bob"),
        ("k4", 2): ("00.7", "late", "team|bob"),
        ("k4", 3): ("00.1", "early", "bob"),
        ("k5", 1): ("00.1", "a", "alice"),
        ("k5", 2): ("00.2", "b", long),
        ("k5", 3): ("00.2", "b", long),
        ("k6", 1): ("", "gone", "alice"),
        ("k7", 1): ("", "again", "alice"),
        ("k8", 1): ("", "first|team|bob", ""),
        ("k8", 2): ("00.3", "second", "bob"),
        ("k9", 1): ("00.7", "late", "alice"),
        ("k9", 2): ("00.1", "early", "alice"),
        ("k10", 1): ("00.1", "late", "bob"),
        ("k10", 2): ("00.1", "early", "alice"),
        ("k11", 1): ("00.1", "leak", "alice"),
        ("k11", 2): ("", "leak", "alice"),
        ("k12", 1): ("00.7", "late", "alice"),
        ("k12", 2): ("", "leak", "alice"),
        ("k13", 1): ("00.1", "leak", "alice"),
        ("k13", 2): ("00.1", "leak", "alice"),
        ("k14", 1): ("00.1", "late|team|bob", ""),
        ("k15", 1): ("00.1", "late|team|bob", ""),
        ("k16", 1): ("00.1", "leak", "alice"),
        ("k17", 1): ("00.1", "r" * REASON_MAX, "bob"),
        ("k17", 2): ("00.2", "", "bob"),
    }


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_history_row_the_copy_holds_is_left_as_it_is(tmp_path: Path) -> None:
    """On clickhouse-local. `keep_history_row` writes nothing when the copy holds the
    version's history row, though the head holds other columns since, as a scrub in place
    leaves them: no second row, and the held one keeps its quote."""
    from server.memory.store import redaction
    from tests.unit import clickhouse_local

    head = _version_row("ns1", "k1", _M, 2, "a" * 64, evidence="")
    held = _version_row("ns1", "k1", _M, 2, "a" * 64, evidence="a quote")

    async def kept() -> list[Any]:
        ch = clickhouse_local.KeptCH(tmp_path, *(clickhouse_local.ddl(t) for t in _TABLES))
        ch.create(_insert("memory", head), _insert("memory_versions", held))
        await redaction.keep_history_row(("o", "ns1", "a", "u", "-", "k1"), _M, 2, ch=ch)
        return await ch.query_all("SELECT evidence FROM loom.memory_versions")

    assert asyncio.run(kept()) == [{"evidence": "a quote"}]


def test_a_kept_head_s_history_row_takes_the_columns_the_history_view_copies() -> None:
    """`keep_history_row` writes the row `memory_versions_mv` would have: the columns its
    SELECT names, by name, as schema.sql has it."""
    from server.core.paths import REPO_ROOT
    from server.memory.store import redaction

    schema = (REPO_ROOT / "schemas" / "schema.sql").read_text()
    view = schema[schema.index("CREATE MATERIALIZED VIEW IF NOT EXISTS loom.memory_versions_mv") :]
    select = view[view.index("AS SELECT") + len("AS SELECT") : view.index("FROM loom.memory")]
    copied = tuple(c.strip().rstrip(",") for c in select.splitlines() if c.strip())
    assert sorted(redaction.HISTORY_COLUMNS) == sorted(set(copied)) == sorted(copied)


def test_the_export_refuses_a_session_erasure_no_receipt_follows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A session saga whose receipt failed until it was abandoned, or that the ledger
    dropped unfinished, may have deleted turns the record would not name: its started row
    outlives the ledger's, and the export refuses until a request completes for it. When
    every start of it left open names no run, an older build's, a completed row the ledger
    still holds closes it only when its census is later than its last start by more than
    the erasure ledger's 60-second clock bound and the census's second; it closes none
    that names a run, which only that run's own rows close. Another org's is not this
    export's, and a deleted org's goes with its deletion. One run again is closed by
    another request's receipt only from 7 days after its last start."""

    scope = json.dumps({"namespace": "n", "session_id": "s1"})

    def row(
        erasure_id: str,
        org: str,
        last: str = "2000-01-01 00:00:05.000",
        at: str = "2000-01-01 00:00:05.000",
        run_open: int = 0,
    ) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "org": org,
            "scope_value": scope,
            "started_at": at,
            "last_started": last,
            "run_open": run_open,
        }

    out = tmp_path / "carry.jsonl"
    # e-1 completed at 00:00:00 in the ledger, with a census at 23:59:30 past the ledger's
    # clock bound after its last start.
    ledger_run = row("e-1", "o", at="1999-12-31 23:58:00.000", last="1999-12-31 23:58:28.900")
    held = _store(started=[ledger_run, row("e-x", "x")])
    assert asyncio.run(restore_carry.export(held, out, orgs={"o"})) == 0
    capsys.readouterr()
    out.unlink()
    # The same, a start that names a run left open: the ledger's row is another run's.
    ran = _store(started=[ledger_run | {"run_open": 1}])
    assert asyncio.run(restore_carry.export(ran, out, orgs={"o"})) == 2
    assert "e-1 (o " in capsys.readouterr().err and not out.exists()
    again = row("e-r", "o", last="2000-01-31 00:00:05.000")
    ch = _store(started=[ledger_run, row("e-s", "o"), row("e-x", "x"), again])
    assert asyncio.run(restore_carry.export(ch, out, orgs={"o"})) == 2
    err = capsys.readouterr().err
    assert (
        "session erasures have a start that neither the erasure.completed audit row of its own "
        "run, its erasure.failed row followed by a receipt whose census is more than a minute "
        "after it, nor a receipt the apply wrote in its own process closes" in err
    )
    started = (
        "started 2000-01-01T00:00:05+00:00, closed by a receipt from 2000-01-08T00:00:05+00:00"
    )
    assert f"e-s (o {scope}, {started})" in err
    last = (
        "started 2000-01-01T00:00:05+00:00, last run 2000-01-31T00:00:05+00:00, closed by a "
        "receipt from 2000-02-07T00:00:05+00:00"
    )
    assert f"e-r (o {scope}, {last})" in err
    assert "e-1" not in err and "e-x" not in err
    assert "send `erasure.request` for each session again until it completes from" in err
    assert not out.exists()
    # A run again after the ledger's completed row, which stopped before its first
    # checkpoint: the ledger's row of the saga is the earlier run's. So may be one that
    # started after that run's census and before its completed row, or reads as started
    # in the census's second, or before it within the skew.
    for last in (
        "2000-01-01 00:00:05.000",
        "1999-12-31 23:59:45.000",
        "1999-12-31 23:59:30.400",
        "1999-12-31 23:58:30.000",
    ):
        rerun = _store(started=[row("e-1", "o", at="1999-12-31 23:58:00.000", last=last)])
        assert asyncio.run(restore_carry.export(rerun, out, orgs={"o"})) == 2, last
        assert "e-1 (o " in capsys.readouterr().err
        assert not out.exists()
    (read,) = ch.statements("AS run_open")
    assert read.kind == "raw_stream"
    assert read.params == {"since": PROVED.replace(tzinfo=None), "run_days": 7, "skew": 61}

    # A record not whole bounds nothing: every start the log holds is read, from the epoch.
    for changes in ([], [_change(NOW - timedelta(days=2), LANDED, 0, held=0)]):
        stale = _store(started=[row("e-s", "o")], changes=changes)
        assert asyncio.run(restore_carry.export(stale, out, orgs={"o"})) == 2
        assert f"e-s (o {scope}, started " in capsys.readouterr().err
        (read,) = stale.statements("AS run_open")
        assert read.params["since"] == datetime(1970, 1, 1)
    # A suspended org's request is refused: the line says so.
    suspended = _store(started=[row("e-s", "o")], states={"o": "suspended"})
    assert asyncio.run(restore_carry.export(suspended, out)) == 2
    err = capsys.readouterr().err
    assert f"e-s (o suspended {scope}, started " in err and "resume a suspended org" in err
    for state in ("deleting", "deleted"):
        deleted = _store(started=[row("e-s", "o")], states={"o": state})
        assert asyncio.run(restore_carry.export(deleted, out, orgs={"o"})) == 0
        out.unlink()


def test_a_point_older_than_the_audit_logs_session_erasures_is_refused_unless_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The audit log's retention bounds the session erasures the record holds: a session's
    erasure records no refusal, so one erased since an older point is named by no line.
    The retention is the one its TTL carries, not this process's setting."""
    from server.settings import settings

    monkeypatch.setattr(settings, "retention_audit_log_days", 7)
    kept = tmp_path / "forever.jsonl"
    assert asyncio.run(restore_carry.export(_store(), kept)) == 0
    forever = json.loads(kept.read_text().splitlines()[0])["sessions_from"]
    assert datetime.fromisoformat(forever) == PROVED + timedelta(days=7)
    out = tmp_path / "later.jsonl"
    store = _store(audit_days=30)
    assert asyncio.run(restore_carry.export(store, out)) == 0
    header = json.loads(out.read_text().splitlines()[0])
    # Open session starts are read from the retention's bound, where the audit log holds
    # every row; a saga whose start it dropped may have deleted for 7 days after it.
    (started,) = store.statements("AS run_open")
    assert started.params["since"].replace(tzinfo=UTC) == NOW - timedelta(days=30)
    assert datetime.fromisoformat(header["sessions_from"]) == NOW - timedelta(days=23)
    copy = _Copy(monkeypatch, _copy())
    old = NOW - timedelta(days=40)
    assert _run(out, apply=False, ch=copy.ch, point=old) == 2
    assert "older than the session erasures the record holds" in capsys.readouterr().err
    rc = asyncio.run(
        restore_carry.apply_record(
            out, old, backup_end=old, apply=False, ch=copy.ch, past_window=True
        )
    )
    assert rc == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert "the session erasures that deleted before " in captured.out
    assert "carried only where the ledger or a receipt still held them" in captured.out
    # No erasure is named: the summary says so, and counts none.
    assert "the record may lack session erasures since the point" in captured.err
    assert "erasures are not carried" not in captured.err
    # A TTL Loom does not compose, or one it cannot read, tells nothing: refused.
    odd = _store(audit_ttl="toDate(ts) + toIntervalDay(7)")
    assert asyncio.run(restore_carry.export(odd, tmp_path / "odd.jsonl")) == 2
    assert "the audit log's TTL could not be read, or is not one Loom" in capsys.readouterr().err
    assert not (tmp_path / "odd.jsonl").exists()


def test_a_point_before_a_longer_audit_retention_landed_is_refused_unless_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shorter audit retention followed by a longer one: a part written under the
    shorter one keeps its expiry, so the record holds session erasures from the longer
    one's landing, or the export less the shorter one when that is earlier, and a saga's 7
    days, not from the longer one's bound. Landed 20 days ago, a 15-day-old point is
    refused; 2 days ago, every point is, as before its `landed` row, and once no row, or
    no row younger than a day, proves the TTL."""
    from server.storage.audit_retention import ISSUED

    landed = NOW - timedelta(days=20)  # 30 days, in place of 7

    def raised(at: datetime) -> list[dict[str, Any]]:
        """The 7 days proved before the raise, and the 30 proved again an hour ago."""
        proved = _change(at - timedelta(days=3), LANDED, 7, held=7)
        again = _change(NOW - timedelta(hours=1), LANDED, 30, held=30)
        return [proved, _change(at, ISSUED, 30, 7), _change(at, LANDED, 30, held=7), again]

    out = tmp_path / "carry.jsonl"
    store = _store(audit_days=30, changes=raised(landed))
    assert asyncio.run(restore_carry.export(store, out)) == 0
    header = json.loads(out.read_text().splitlines()[0])
    (started,) = store.statements("AS run_open")
    assert started.params["since"].replace(tzinfo=UTC) == landed
    assert datetime.fromisoformat(header["sessions_from"]) == landed + timedelta(days=7)
    copy = _Copy(monkeypatch, _copy())
    old = NOW - timedelta(days=15)
    assert _run(out, apply=False, ch=copy.ch, point=old) == 2
    assert "older than the session erasures the record holds" in capsys.readouterr().err
    rc = asyncio.run(
        restore_carry.apply_record(
            out, old, backup_end=old, apply=False, ch=copy.ch, past_window=True
        )
    )
    assert rc == restore_carry.UNCARRIED_EXIT
    assert "the record may lack session erasures since the point" in capsys.readouterr().err
    assert _run(out, apply=False, ch=copy.ch, point=NOW - timedelta(days=10)) == 0
    capsys.readouterr()
    for name, changes in (
        ("recent.jsonl", raised(NOW - timedelta(days=2))),
        (
            "pending.jsonl",
            [
                _change(NOW - timedelta(hours=2), LANDED, 7, held=7),
                _change(NOW - timedelta(hours=1), ISSUED, 30, 7),
            ],
        ),
    ):
        path = tmp_path / name
        assert asyncio.run(restore_carry.export(_store(audit_days=30, changes=changes), path)) == 0
        header = json.loads(path.read_text().splitlines()[0])
        assert datetime.fromisoformat(header["sessions_from"]) == NOW, name
    # The pass stopped before its `landed` row and its `issued` row left with its part:
    # nothing proves the 30 days, so every point is refused until a pass proves them.
    # A proof a day old may outlive rows written after it, merged away first: the same.
    for name, changes in (("gone.jsonl", []), ("stale.jsonl", raised(landed)[:3])):
        gone = tmp_path / name
        store = _store(audit_days=30, changes=changes)
        assert asyncio.run(restore_carry.export(store, gone)) == 0
        header = json.loads(gone.read_text().splitlines()[0])
        assert datetime.fromisoformat(header["sessions_from"]) == NOW + timedelta(days=7)
        assert _run(gone, apply=False, ch=copy.ch, point=old) == 2
        assert "older than the session erasures the record holds" in capsys.readouterr().err
    # Kept for good after 14 days: from the landing.
    forever = tmp_path / "forever.jsonl"
    removed = [
        _change(landed - timedelta(days=3), LANDED, 14, held=14),
        _change(landed, ISSUED, 0, 14),
        _change(landed, LANDED, 0, held=14),
        _change(NOW - timedelta(hours=1), LANDED, 0, held=0),
    ]
    assert asyncio.run(restore_carry.export(_store(changes=removed), forever)) == 0
    header = json.loads(forever.read_text().splitlines()[0])
    assert datetime.fromisoformat(header["sessions_from"]) == landed + timedelta(days=7)


def test_a_point_before_an_older_build_last_ran_is_refused_unless_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build before the receipts' migration wrote an erasure's receipt best effort, and a
    session erasure's start too, so a session one ran may have neither row once the ledger
    drops the saga, and another erasure it completed no receipt to name it by once its
    request is older than the ledger, whatever the audit log keeps. The record holds
    erasures from that build's last beat and the time it may have run on after it; a
    point before then is refused, and with `--past-erasure-window` the apply says which
    may be missing and exits 3."""
    from server.core import instances

    out = tmp_path / "carry.jsonl"
    store = _store(older_build=timedelta(days=10))  # the audit log kept for good
    # A command of such a build beats into no row: the export must be told when the last
    # one stopped, here before that build's last beat.
    assert asyncio.run(restore_carry.export(store, out)) == 2
    assert "pass --older-commands-stopped with when the last one stopped" in (
        capsys.readouterr().err
    )
    assert not out.exists()
    # Before its scans: the beats' read is the export's only read past the workers' check.
    assert len(store.statements("WHERE schema_version <")) == 1
    assert store.statements("FROM loom.erasure_requests FINAL") == []
    commands = NOW - timedelta(days=20)
    assert asyncio.run(restore_carry.export(store, out, commands_stopped=commands)) == 0
    header = json.loads(out.read_text().splitlines()[0])
    assert datetime.fromisoformat(header["sessions_from"]) == PROVED + timedelta(days=7)
    after = _after_beat(instances)
    cutover = NOW - timedelta(days=10) + after
    assert datetime.fromisoformat(header["receipts_from"]) == cutover
    assert len(store.statements("WHERE schema_version <")) == 2
    # An older build's beat first seen once the scans ended bounds them at the export's
    # last read of the server's clock.
    first_seen = tmp_path / "first-seen.jsonl"
    bounds = iter([EPOCH, None])

    async def beat_lands(ch: Any, commands_stopped: datetime | None) -> datetime | None:
        return next(bounds)

    with monkeypatch.context() as m:
        m.setattr(restore_carry, "_receipts_from", beat_lands)
        assert asyncio.run(restore_carry.export(_store(), first_seen)) == 0
    since = json.loads(first_seen.read_text().splitlines()[0])["receipts_from"]
    assert datetime.fromisoformat(since) == NOW
    # One that stopped after that beat, as one resuming an erasure (`erasure-re-verify
    # --resume`) after every server of its build stopped, is the bound.
    resumed = tmp_path / "resumed.jsonl"
    commands = cutover + timedelta(days=3)
    assert asyncio.run(restore_carry.export(store, resumed, commands_stopped=commands)) == 0
    since = json.loads(resumed.read_text().splitlines()[0])["receipts_from"]
    assert datetime.fromisoformat(since) == commands
    # A store no older build ever ran on holds them all.
    fresh = tmp_path / "fresh.jsonl"
    assert asyncio.run(restore_carry.export(_store(), fresh)) == 0
    since = json.loads(fresh.read_text().splitlines()[0])["receipts_from"]
    assert datetime.fromisoformat(since) == EPOCH + after

    copy = _Copy(monkeypatch, _copy())
    before = cutover - timedelta(seconds=1)
    assert _run(out, apply=True, ch=copy.ch, point=before) == 2
    err = capsys.readouterr().err
    assert "older than the last run of a build that wrote an erasure's receipt" in err
    assert (
        f"or of a command of one ({cutover.isoformat()}): a session it erased" in err
        and "--past-erasure-window" in err
    )
    assert copy.issued == []
    rc = asyncio.run(
        restore_carry.apply_record(
            out, before, backup_end=before, apply=False, ch=copy.ch, past_window=True
        )
    )
    assert rc == restore_carry.UNCARRIED_EXIT
    captured = capsys.readouterr()
    assert f"older build ran, to {cutover.isoformat()}, are carried only" in captured.out
    assert (
        f"that an older build completed, to {cutover.isoformat()}, is named only where a "
        "receipt or its ledger row still held it" in captured.out
    )
    assert "the record may lack session erasures since the point" in captured.err
    assert _run(resumed, apply=True, ch=copy.ch, point=commands - timedelta(seconds=1)) == 2
    assert f"or of a command of one ({commands.isoformat()})" in capsys.readouterr().err
    # From the cutover on, the record holds them all.
    assert _run(out, apply=False, ch=copy.ch, point=cutover) == 0
    captured = capsys.readouterr()
    assert "older build" not in captured.out + captured.err
    # Within an older build's live window and drain of its beat, the bound is past the
    # export: every point is refused. The beat is a second before the clock the export
    # reads, not before `NOW`, which is as old as the module's collection.
    recent = tmp_path / "recent.jsonl"
    store = _store(older_build=timedelta(seconds=1), clock=[datetime.now(UTC)])
    assert asyncio.run(restore_carry.export(store, recent, commands_stopped=EPOCH)) == 0
    header = json.loads(recent.read_text().splitlines()[0])
    bound = datetime.fromisoformat(header["receipts_from"])
    assert bound > datetime.fromisoformat(header["exported_at"])
    assert _run(recent, apply=True, ch=copy.ch, point=NOW - timedelta(hours=1)) == 2
    assert f"or of a command of one ({bound.isoformat()}): a session" in capsys.readouterr().err


def test_the_exports_bounds_hold_however_long_its_scans_take(tmp_path: Path) -> None:
    """90 s of scans between the export's clock read and its heartbeat query leave the
    cutoff at the older build's beat itself, plus its live window and drain. The ledger's
    and the audit log's bounds are taken on the server's clock once every scan ended, the
    open starts' scan from the retention's bound on the same clock."""
    from server.core import instances

    clock = [NOW]

    def scanned(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        clock[0] += timedelta(seconds=90)
        return []

    out = tmp_path / "carry.jsonl"
    store = _store(
        older_build=timedelta(days=10),
        started=scanned,
        sessions=scanned,
        audit_days=30,
        clock=clock,
    )
    assert asyncio.run(restore_carry.export(store, out, commands_stopped=EPOCH)) == 0
    header = json.loads(out.read_text().splitlines()[0])
    after = _after_beat(instances)
    assert datetime.fromisoformat(header["receipts_from"]) == NOW - timedelta(days=10) + after
    read = NOW + timedelta(seconds=180)  # the open starts' scan, then the receipts'
    sessions_from = datetime.fromisoformat(header["sessions_from"])
    assert sessions_from == read - timedelta(days=23)
    assert datetime.fromisoformat(header["erasures_from"]) == read - timedelta(days=89)
    (started,) = store.statements("AS run_open")
    since = started.params["since"].replace(tzinfo=UTC)
    assert since == NOW - timedelta(days=30) and sessions_from - since >= timedelta(days=7)


def test_the_copys_unfinished_erasures_leave_out_a_stale_session_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A session saga's straggler checkpoint can outlive its completed row: it is no
    erasure to send again, which would purge turns written since."""
    copy = _Copy(monkeypatch, _copy())
    assert _run(_record(tmp_path, _refusal(AFTER)), apply=False, ch=copy.ch) == 0
    (read,) = copy.ch.statements("status != 'completed'")
    assert "(scope_type != 'session' OR requested_at > now() - INTERVAL 6 DAY)" in read.sql


def test_a_point_past_the_erasure_window_carries_the_rest_when_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    old = NOW - timedelta(days=95)
    path = _record(tmp_path, _delete(AFTER))
    assert _run(path, apply=True, ch=copy.ch, point=old) == 2
    rc = asyncio.run(
        restore_carry.apply_record(
            path, old, backup_end=old, apply=True, ch=copy.ch, past_window=True
        )
    )
    assert rc == 0 and copy.names() == ["memory.delete"]


def test_a_copy_that_is_the_copys_head_is_listed_as_the_apply_scrubs_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A redaction's scrub of its copies stops at the live head: a copy that is the
    copy's head is scrubbed by its own entry, in place. Two redactions of one memory in
    one second with other texts are two calls."""

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        head = {"served": '"a"', **_NOTHING_BESIDE}
        return [{"mid": m, "version": v, **head} for m, v in params["pairs"] if v == 5]

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.memory FINAL", heads)))
    named = _redaction(AFTER)
    other = named | {"version": 3, "sha": "d" * 64}
    path = _record(tmp_path, named, named | {"version": 5}, other)
    assert _run(path, apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    for version in (3, 4, 5):
        assert f"v{version} at {_iso(AFTER)}: would issue" in out


@pytest.mark.parametrize(
    ("served", "status"),
    [
        ('"the text"', "issued, its value kept, which the store's head still serves"),
        ('"other text"', "issued"),
    ],
)
def test_a_version_stored_with_no_hash_keeps_its_head_by_the_hash_of_its_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    served: str,
    status: str,
) -> None:
    """A placeholder hash is the same for every text: the store's head is compared by the
    hash of the value it serves with the value the copy's head serves."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    beside = {"head_quotes": "d" * 64, "head_terms": "f" * 64}
    exported = restore_carry._head_keeps("0", "c" * 64, '"the text"', beside)
    value = restore_carry._value_sha('"the text"')
    assert exported == {"head_keeps": 0, "head_value": value, **beside}
    no_head = {"head_keeps": 0, "head_value": "", "head_quotes": "", "head_terms": ""}
    empty = {"head_quotes": "", "head_terms": ""}
    assert restore_carry._head_keeps("0", "0", "", empty) == no_head
    # Another text: the digests of what its head holds beside it are of no use.
    assert restore_carry._head_keeps("c" * 64, "e" * 64, '"x"', beside) == no_head

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        head = {"served": served, **_NOTHING_BESIDE}
        return [{"mid": m, "version": v, **head} for m, v in params["pairs"]]

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.memory FINAL", heads)))
    calls: list[dict[str, Any]] = []

    async def redact(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(redacted=True, refused_head=False, redacted_at=None), ()

    async def no_cache(org: str, memory_key: str, **_: Any) -> int:
        return 0

    async def target(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return SimpleNamespace(
            memory_id=memory_id,
            namespace="n",
            redacted_at=None,
            **_KEY,
            memory_type="semantic",
            tags=[],
        )

    monkeypatch.setattr(curation, "redact_version_with_copies", redact)
    monkeypatch.setattr(memory_repo, "find_history_target", target)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, no_cache)
    entry = _redaction(AFTER) | {"sha": "0"} | exported
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert f"v4 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    assert [c["scrub_head"] for c in calls] == ([True] if status == "issued" else [])


def test_a_point_past_the_erasure_window_names_the_erasures_it_cannot_carry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Their refusals are carried, their deletes are not: each is named by the line of
    the record that holds its scope, never the user id, and the apply exits 3."""
    copy = _Copy(monkeypatch, _copy())
    old = NOW - timedelta(days=95)
    user = _refusal(AFTER) | {"scope_kind": "user_id", "scope_value": "u7"}
    space = _refusal(AFTER) | {"scope_kind": "namespace", "scope_value": "n9"}
    carried = _refusal(AFTER) | {"scope_kind": "user_id", "scope_value": "u1"}
    before = _refusal(old - timedelta(days=1)) | {"scope_kind": "user_id", "scope_value": "u0"}
    path = _record(tmp_path, user, space, carried, before, _erasure(AFTER))
    rc = asyncio.run(
        restore_carry.apply_record(
            path, old, backup_end=old, apply=False, ch=copy.ch, past_window=True
        )
    )
    assert rc == 3
    captured = capsys.readouterr()
    assert f"an erasure of the user_id of o at line 2 of {path} is not carried" in captured.out
    assert f"an erasure of the namespace of o at line 3 of {path} is not carried" in captured.out
    assert "erasures; send `erasure.request` for it again\n" in captured.out  # the namespace's
    assert "u7" not in captured.out and "n9" not in captured.out
    assert " u1 " not in captured.out and " u0 " not in captured.out
    assert "2 erasures are not carried" in captured.err


def test_a_skipped_erasure_the_ledger_ttl_may_have_dropped_is_not_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copy = _Copy(
        monkeypatch, _copy(RecordingCH().on("IN {ids:Array(UUID)} AND status = 'completed'", []))
    )
    entry = _erasure(BEFORE) | {"requested_at": _iso(NOW - timedelta(days=89, hours=1))}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert copy.ch.statements("IN {ids:Array(UUID)} AND status = 'completed'") == []


_SESSION = {
    "scope_type": "session",
    "scope_value": json.dumps({"namespace": "n", "session_id": "s1"}),
}


def test_a_carried_session_erasure_runs_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A session's erasure records no refusal: no scope of the record waits on it. Its
    rerun's ledger rows, which leave 7 days after their request, are written at the
    apply's time, for a later apply to read. Its run writes its own start row (`run_saga`
    with `started` unset), as a recovery run does, and skips no step the copy shows done:
    the saga fences no write, so the copy holds the turns written after a step ran, which
    its last run deleted. Its receipt is the apply's own (`restore_carry_apply`)."""
    from server.erasure.app import saga as saga_app
    from server.erasure.app.saga_steps import SESSION_STEPS, authority_steps

    ledger = _ledger("in_progress", [n for n, _ in authority_steps(SESSION_STEPS)]) | {
        "saga_scope": "session"
    }
    copy = _Copy(
        monkeypatch,
        _copy(RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [ledger])),
    )
    issue = saga_app.run_saga

    async def in_apply(**kwargs: Any) -> Any:
        assert saga_app._IN_APPLY.get()
        return await issue(**kwargs)

    monkeypatch.setattr(saga_app, "run_saga", in_apply)
    old = {"requested_at": _iso(NOW - timedelta(days=20))}
    entry = _erasure(AFTER) | _SESSION | old
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert f"{entry['id']} (o session) at {_iso(AFTER)}: would issue\n" in capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((name, saga),) = copy.issued
    assert name == "erasure" and "started" not in saga
    assert saga["previously_completed"] == restore_carry._not_restored()
    assert saga["row"]["actor"].startswith(erasure_ledger.APPLY_ACTOR_PREFIX)
    assert saga["requested_at"] >= NOW.replace(tzinfo=None)
    assert saga["row"]["requested_at"] == saga["requested_at"]


def test_a_session_erasure_whose_last_census_is_before_the_point_runs_no_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backup between the census of the saga's last run, which found the session empty,
    and its receipt: the copy holds the deletes, the turns written to the session since,
    which the saga kept, and its unfinished checkpoint. No step runs, and the receipt and
    completed row are written, so the recovery worker resumes no checkpoint, whose census
    would count those turns and reopen the steps. The census saw its deletes land: the
    write bound does not apply, and one within the clocks' skew of the point runs the
    saga again."""
    from server.erasure.app import saga
    from server.erasure.app.saga_steps import SESSION_STEPS, authority_steps

    ledger = _ledger("in_progress", [n for n, _ in authority_steps(SESSION_STEPS)]) | {
        "saga_scope": "session"
    }
    copy = _Copy(
        monkeypatch,
        _copy(RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", [ledger])),
    )
    unrun: list[tuple[Any, ...]] = []

    async def complete(*args: Any) -> None:
        assert saga._IN_APPLY.get()  # its receipt is the apply's own
        unrun.append(args)

    monkeypatch.setattr(saga, "complete_session_carried", complete)
    census = POINT - timedelta(minutes=2)
    assert census > POINT - restore_carry.margin()
    entry = _erasure(AFTER) | _SESSION | {"verified_at": _iso(census)}
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    line = f"{entry['id']} (o session) at {_iso(AFTER)}: would issue, {restore_carry._UNRUN}\n"
    assert line in capsys.readouterr().out and unrun == []
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert f"at {_iso(AFTER)}: issued, {restore_carry._UNRUN}\n" in capsys.readouterr().out
    assert copy.issued == []
    ((input_obj, row, erasure_id, verified),) = unrun
    assert erasure_id == entry["id"] and input_obj.scope_type == "session"
    assert verified == census.replace(tzinfo=None)
    assert row["actor"].startswith(erasure_ledger.APPLY_ACTOR_PREFIX)
    assert row["requested_at"] >= NOW.replace(tzinfo=None)
    assert [op for op, _ in copy.audits] == ["erasure.request"]
    skewed = POINT - timedelta(seconds=CLOCK_MARGIN_S - 1)
    late = _erasure(AFTER) | _SESSION | {"verified_at": _iso(skewed)}
    assert _run(_record(tmp_path, late), apply=True, ch=copy.ch) == 0
    assert [name for name, _ in copy.issued] == ["erasure"] and len(unrun) == 1


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_merge_that_keeps_a_checkpoint_in_the_point_s_second_leaves_both_reads_empty() -> None:
    """On clickhouse-local: a session saga's last run checkpointed every step and found
    the session empty 2 minutes before the backup, and its completed row and the backup's
    start fell in one second. Before a merge, the trusted read (`<` the point) names the
    checkpoint; once a merge kept only the completed row, neither it nor the
    later-checkpoint read (`>`) names the saga (`_ledger_unproven`)."""
    from server.core.datetimes import to_naive_utc_second
    from server.erasure.app.saga import SESSION_CARRIED_STEPS
    from server.erasure.store.ledger import trusted_row
    from tests.unit import clickhouse_local

    eid, census = "00000000-0000-0000-0000-0000000000e1", POINT - timedelta(minutes=2)

    def ledger(at: datetime, version: int, status: str) -> str:
        def naive(t: datetime) -> str:
            return t.strftime("%Y-%m-%d %H:%M:%S")

        row = {"id": eid, "org": "o", "scope_type": "session", "scope_value": "s"}
        row |= {"requester": "r", "status": status, "version": version, "actor": "human:d"}
        row |= {"requested_at": naive(census - timedelta(seconds=20))}
        row |= {"steps_completed": sorted(SESSION_CARRIED_STEPS)}
        return json.dumps(row | {"last_checkpoint_at": naive(at)})

    rows = [ledger(census - timedelta(seconds=1), 1, "in_progress"), ledger(POINT, 2, "completed")]
    setup = [clickhouse_local.ddl("erasure_requests")]
    setup += [_insert("erasure_requests", r) for r in rows]
    local = clickhouse_local.LocalCH(*setup)
    actor = f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    held = asyncio.run(trusted_row("o", eid, before=POINT, actor=actor, ch=local))
    assert held is not None and SESSION_CARRIED_STEPS <= set(held["done"])
    merged = clickhouse_local.LocalCH(*setup, "OPTIMIZE TABLE loom.erasure_requests FINAL")
    assert asyncio.run(trusted_row("o", eid, before=POINT, actor=actor, ch=merged)) is None
    params = {"ids": [eid], "point": to_naive_utc_second(POINT), "actor": actor}
    assert clickhouse_local.run(merged.setup, restore_carry._LATER_CHECKPOINTS, params) == []


def test_a_session_census_before_the_point_the_copy_s_ledger_does_not_prove_is_not_carried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The last run's census found the session empty 2 minutes before the point, and the
    copy's ledger holds no checkpoint of the saga from before the point naming every step:
    none, as when a merge kept only a row in the point's second, or one with a step left.
    The copy holds the turns written since the census, or, with a point later than the
    backup's start, the turns the steps deleted: no step runs, the entry is not carried
    and the apply exits 3. A copy that holds no row of the session runs every step, which
    finds nothing to delete."""
    from server.erasure.app.saga_steps import SESSION_STEPS, authority_steps

    census = POINT - timedelta(minutes=2)
    assert census < POINT - timedelta(seconds=CLOCK_MARGIN_S)
    entry = _erasure(POINT) | _SESSION | {"verified_at": _iso(census)}
    entry["requested_at"] = _iso(census - timedelta(seconds=20))
    steps = [n for n, _ in authority_steps(SESSION_STEPS)]
    left = _ledger("in_progress", steps[:-1]) | {"saga_scope": "session"}

    def copy_of(held: list[dict[str, Any]], rows: int) -> _Copy:
        ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", held)
        copy = _Copy(monkeypatch, _copy(ch))
        copy.sessions[_SESSION["scope_value"]] = rows
        return copy

    for held in ([], [left]):
        for apply in (False, True):
            copy = copy_of(held, 1)
            assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch) == 3
            out, err = capsys.readouterr()
            assert "naming every step, which a copy from before the census lacks" in out
            assert "and the copy holds 1 rows of the session" in out
            assert "1 erasures are not carried" in err
            assert copy.names() == [] and copy.audits == []
        copy = copy_of(held, 0)
        assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
        assert copy.names() == ["erasure"]


def test_a_session_completion_in_the_copy_stands_only_for_a_last_census_before_the_point(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The recovery worker can list a session saga before a run completes it and resume it
    once a turn lands: that run deletes the turn. A completed row the copy holds from
    before the point stands for the saga's last run only when that run's census is
    earlier than the point less the clocks' skew. Else every step runs. With no census
    time in the file (a receipt of it names none, or the audit log holds no receipt of a
    saga the ledger holds), the erasure's time there stands for it. While the backup ran,
    from the skew before the point to the skew after its end, the copy's rows of the
    session may be turns the run deleted or turns written since: a copy that holds any is
    not carried, and no step runs, even when its completed row names the last census; in
    one that holds none every step runs and finds nothing to delete. The apply's own
    completed row stands for the run, so the record applied again issues nothing."""

    completed = [_ledger("completed", []) | {"saga_scope": "session"}]

    def applied(
        entry: dict[str, Any],
        *,
        apply: bool = True,
        again: bool = False,
        census: datetime | None = None,
        rows: int = 0,
        rc: int = 0,
        end: datetime = POINT,
    ) -> list[str]:
        held = [row | {"verified_at": census} for row in completed]
        ch = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", held)
        ch.on("SELECT 1 AS hit FROM loom.erasure_requests", [{"hit": 1}] if again else [])
        copy = _Copy(monkeypatch, _copy(ch))
        copy.sessions[_SESSION["scope_value"]] = rows
        assert _run(_record(tmp_path, entry), apply=apply, ch=copy.ch, backup_end=end) == rc
        return copy.names()

    later = _erasure(AFTER) | _SESSION | {"verified_at": _iso(POINT + timedelta(minutes=5))}
    assert applied(later, apply=False, rows=3) == []
    assert f"at {_iso(AFTER)}: would issue\n" in capsys.readouterr().out
    assert applied(later, rows=3) == ["erasure"]
    assert f"at {_iso(AFTER)}: issued, residue 0\n" in capsys.readouterr().out
    assert applied(later, again=True) == []
    assert ": skipped: completed in the copy by an earlier apply\n" in capsys.readouterr().out
    early = POINT - timedelta(seconds=CLOCK_MARGIN_S + 1)
    assert applied(later | {"verified_at": _iso(early)}, rows=3) == []
    assert ": skipped: completed in the copy\n" in capsys.readouterr().out
    # The only run completed within the skew before the backup started, by a process clock
    # that may trail the backup's: its completed row names the last census, and the copy holds
    # turns of the session, a turn written since or one the backup copied before that run
    # deleted it. No step runs, so a turn written since stays, and the apply exits 3.
    skewed = POINT - timedelta(seconds=CLOCK_MARGIN_S - 2)
    last = skewed.replace(microsecond=250000)
    exact = skewed.replace(microsecond=0, tzinfo=None)
    for apply in (False, True):
        near = later | {"verified_at": _iso(last)}
        assert applied(near, apply=apply, census=exact, rows=2, rc=3) == []
        out, err = capsys.readouterr()
        assert "the backup may have run, from the clocks' skew before the point" in out
        assert "and the copy holds 2 rows of the session" in out
        assert "1 erasures are not carried" in err
    # So at the window's lower edge, the skew before the point's second.
    edge = later | {"verified_at": _iso(POINT - timedelta(seconds=CLOCK_MARGIN_S))}
    assert applied(edge, census=exact, rows=2, rc=3) == []
    capsys.readouterr()
    # So with an earlier run's completed row, and with none.
    earlier = exact - timedelta(seconds=1)
    assert applied(later | {"verified_at": _iso(last)}, census=earlier, rows=2, rc=3) == []
    completed.clear()
    assert applied(later | {"verified_at": _iso(last)}, rows=2, rc=3) == []
    # And after the point, within the skew of its whole second, which the backup's start
    # may follow by up to a second; past that every step runs.
    after = POINT + timedelta(seconds=CLOCK_MARGIN_S, milliseconds=500)
    assert applied(later | {"verified_at": _iso(after)}, rows=2, rc=3) == []
    past = later | {"verified_at": _iso(POINT + timedelta(seconds=CLOCK_MARGIN_S + 1))}
    assert applied(past, rows=2) == ["erasure"]
    capsys.readouterr()
    # A census past the backup's end, on a process clock that may lead the backup's, may
    # have run while the backup copied the session's turns, with a turn written since: the
    # copy holds a turn the store kept and no later checkpoint. Within the skew of the
    # end's second the census is read as during the backup, and so is one 5 minutes in,
    # under a backup that ran 10.
    during = later | {"verified_at": _iso(POINT + timedelta(seconds=CLOCK_MARGIN_S + 2))}
    assert applied(during, rows=1, end=POINT + timedelta(seconds=9), rc=3) == []
    assert "after the backup's end (--backup-end)" in capsys.readouterr().out
    assert applied(later, rows=1, end=POINT + timedelta(minutes=10), rc=3) == []
    assert applied(during, rows=1, end=POINT + timedelta(seconds=2), rc=3) == []
    assert applied(during, rows=1, end=POINT + timedelta(seconds=1)) == ["erasure"]
    assert applied(during, end=POINT + timedelta(seconds=9)) == ["erasure"]
    capsys.readouterr()
    # A copy that holds no row of the session holds no turn the run deleted: the steps
    # run, find nothing to delete, and the apply's receipt closes a start the copy holds.
    assert applied(later | {"verified_at": _iso(last)}) == ["erasure"]
    completed.append(_ledger("completed", []) | {"saga_scope": "session"})
    assert applied(later | {"verified_at": _iso(last)}, census=exact) == ["erasure"]
    older = later | {"verified_at": ""}
    assert applied(older, rows=2) == ["erasure"]
    assert applied(older | {"at": _iso(early)}, rows=2) == []
    assert applied(older | {"at": _iso(last)}, rows=2, rc=3) == []


def test_a_session_run_that_overlaps_the_backup_is_not_carried_whatever_its_census(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A session saga's run deletes from its start on, and its census reads one table after
    another until its time: a turn written behind a table it read stays. Its census found
    the conversations empty 2 seconds before a backup that ran 2 seconds and copied a turn
    written then; it ended 7 seconds past the end and the skew. Run again, every step
    would delete that turn. A run that started before the backup's end and the skew, its
    census from the skew before the point on, is not carried in a copy that holds rows of
    the session; with no start in the file its request stands for it. One that started
    later deleted after the backup copied every table: every step runs."""
    copy = _Copy(
        monkeypatch, _copy(RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", []))
    )
    copy.sessions[_SESSION["scope_value"]] = 1
    end = POINT + timedelta(seconds=2)

    def applied(entry: dict[str, Any], *, rc: int = 0) -> list[str]:
        copy.issued.clear()
        assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch, backup_end=end) == rc
        return copy.names()

    census = end + timedelta(seconds=CLOCK_MARGIN_S + 7)
    started = {"verified_at": _iso(census), "run_from": _iso(POINT - timedelta(seconds=3))}
    entry = _erasure(census + timedelta(seconds=1)) | _SESSION | started
    assert applied(entry, rc=3) == []
    out = capsys.readouterr().out
    assert "not carried: its last run, from its start" in out
    assert "overlaps the time the backup may have run" in out
    # Within the skew of the end's second it overlaps; past it, every step runs.
    edge = entry | {"run_from": _iso(end + timedelta(seconds=CLOCK_MARGIN_S, milliseconds=500))}
    assert applied(edge, rc=3) == []
    late = entry | {"run_from": _iso(end + timedelta(seconds=CLOCK_MARGIN_S + 1))}
    assert applied(late) == ["erasure"]
    # No start in the file: its request's time stands for it.
    unnamed = entry | {"run_from": "", "requested_at": _iso(POINT - timedelta(minutes=1))}
    assert applied(unnamed, rc=3) == []
    asked = unnamed | {"requested_at": _iso(end + timedelta(seconds=CLOCK_MARGIN_S + 1))}
    assert applied(asked) == ["erasure"]
    # A copy that holds no row of the session: every step runs and finds nothing.
    copy.sessions.clear()
    assert applied(entry) == ["erasure"]


def test_an_erasure_within_the_skew_runs_again_whatever_the_write_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure completed before `since`, the point less eight times the write limit and
    the clocks' skew, to the second, is not run again. One within the skew of the point is,
    whatever its scope, even under a write limit that short: its completion is stamped
    on its process's clock, which may lag the backup's, and a session's census is read
    against the copy (`_run_in_backup`)."""
    from server.core import ch

    monkeypatch.setattr(ch, "write_limit_s", lambda: 2)
    point = POINT + timedelta(milliseconds=400)
    at = POINT - timedelta(seconds=CLOCK_MARGIN_S - 0.5)
    assert restore_carry._since(point) == POINT - timedelta(seconds=16 + CLOCK_MARGIN_S)
    assert restore_carry._runs_again(point, _erasure(at) | _SESSION)
    assert restore_carry._runs_again(point, _erasure(at))
    early = POINT - timedelta(seconds=16 + CLOCK_MARGIN_S + 1)
    assert not restore_carry._runs_again(point, _erasure(early) | _SESSION)
    assert not restore_carry._runs_again(point, _erasure(early))


def test_a_session_erasure_runs_every_step_unless_the_copy_holds_its_checkpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each step of a session saga checkpoints before its census. While the copy's ledger
    can hold the saga's rows, one with no checkpoint from before the point naming every
    step is from before the census, or the point is later than the backup's start, and in
    a copy that holds no row of the session every step runs: so does one with a step left.
    Past that window the point decides. The census is read against the point to the
    second, as the ledger stores it."""
    from server.erasure.app import saga
    from server.erasure.app.saga_steps import SESSION_STEPS, authority_steps

    names = [n for n, _ in authority_steps(SESSION_STEPS)]  # a ClickHouse saga's
    census = {"verified_at": _iso(POINT - timedelta(minutes=2))}

    def applied(entry: dict[str, Any], rows: list[Any], point: datetime = POINT) -> list[str]:
        trusted = RecordingCH().on("AND (last_checkpoint_at < {before:DateTime}", rows)
        copy = _Copy(monkeypatch, _copy(trusted))
        unrun: list[str] = []

        async def complete(*args: Any) -> None:
            unrun.append("no step")

        monkeypatch.setattr(saga, "complete_session_carried", complete)
        assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch, point=point) == 0
        return unrun + [name for name, _ in copy.issued]

    held = {"saga_scope": "session"}
    every = [_ledger("in_progress", names) | held]
    young = _erasure(AFTER) | _SESSION | census
    assert applied(young, every) == ["no step"]
    assert applied(young, []) == ["erasure"]
    assert applied(young, [_ledger("in_progress", names[1:]) | held]) == ["erasure"]
    old = young | {"requested_at": _iso(NOW - timedelta(days=6, hours=1))}
    assert applied(old, []) == ["no step"]
    # Stored to the second: one `CLOCK_MARGIN_S` before the point's second is within it.
    edge = young | {"verified_at": _iso(POINT - timedelta(seconds=CLOCK_MARGIN_S))}
    late = POINT + timedelta(milliseconds=700)
    assert applied(edge, every, point=late) == ["erasure"]
    within = young | {"verified_at": _iso(POINT - timedelta(seconds=CLOCK_MARGIN_S + 1))}
    assert applied(within, every, point=late) == ["no step"]


def test_a_skipped_session_erasure_is_required_while_the_ledger_holds_its_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ledger's TTL drops a session saga's rows 7 days after its request, and a
    reader takes them for 6."""
    held = "IN {ids:Array(UUID)} AND status = 'completed'"
    copy = _Copy(monkeypatch, _copy(RecordingCH().on(held, [])))
    old = _erasure(BEFORE) | _SESSION | {"requested_at": _iso(NOW - timedelta(days=6, hours=1))}
    assert _run(_record(tmp_path, old), apply=True, ch=copy.ch) == 0
    assert copy.ch.statements(held) == []
    young = _erasure(BEFORE) | _SESSION | {"requested_at": _iso(NOW - timedelta(days=5))}
    assert _run(_record(tmp_path, young), apply=True, ch=copy.ch) == 2
    assert "the copy holds no completed ledger row" in capsys.readouterr().err


def test_a_dry_run_of_more_than_one_batch_remembers_what_it_would_tombstone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import server.memory.store as memory_repo
    from server.core.naming import is_shadow

    copy = _Copy(monkeypatch, _copy())
    reads: list[int] = []

    async def heads(keys: list[tuple[str, ...]], **_: Any) -> dict[tuple[str, ...], Any]:
        reads.append(len(keys))
        return {k: _head(1) for k in keys if not is_shadow(k[1])}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    deletes = [_delete(AFTER, f"k{n}", 10) for n in range(501)]
    path = _record(tmp_path, *deletes, _delete(AFTER, "k0", 20))
    assert _run(path, apply=False, ch=copy.ch) == 0
    # Each entry's key, and each key once under its derived shadow (`_other_name`).
    assert reads == [1000, 4]
    out = capsys.readouterr().out
    assert out.count(": would issue") == 501
    assert f"m-k0 v20 at {_iso(AFTER)}: skipped: deleted in the copy" in out


def test_a_later_entry_of_a_key_whose_carry_failed_fails_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The batch's read of the key's head may be stale once its tombstone landed: the
    next run reads the copy again."""
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    copy.fail = {"memory.delete"}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _delete(AFTER, "k1", 20))
    assert _run(path, apply=True, ch=copy.ch) == 1
    out = capsys.readouterr().out
    assert out.count(": failed: RuntimeError") == 1
    assert "v20 at " + _iso(AFTER) + ": failed: an earlier entry of the key failed" in out


@pytest.mark.parametrize(
    ("org", "namespace", "scope", "audited"),
    [("*", "*", "global", ("-", "-")), ("o", "*", "org", ("o", "-"))],
)
def test_a_wider_pattern_is_added_with_its_stored_scope_and_audited_where_it_reaches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    org: str,
    namespace: str,
    scope: str,
    audited: tuple[str, str],
) -> None:
    copy = _Copy(monkeypatch, _copy())
    entry = _pattern(AFTER) | {"org": org, "namespace": namespace, "scope": scope}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    ((_, added), _author) = copy.issued
    assert (added.org, added.namespace, added.scope) == (org, namespace, scope)
    ((op, audit),) = copy.audits
    assert op == "blacklist.add" and (audit["org"], audit["namespace"]) == audited


@pytest.mark.parametrize(
    ("at", "redacted_at", "ended", "status"),
    [
        # The backup caught the redaction running: scrubbed again, once.
        (AFTER, BEFORE, False, "issued"),
        (AFTER, BEFORE, True, "skipped: redacted in the copy"),
        # An earlier apply's redaction failed after its version was marked.
        (BEFORE - timedelta(days=1), NOW + timedelta(minutes=1), False, "issued"),
        # A redaction the backup holds whole.
        (
            BEFORE - timedelta(days=1),
            BEFORE - timedelta(days=1),
            False,
            "skipped: redacted in the copy",
        ),
    ],
)
def test_a_redaction_that_may_have_stopped_before_its_derived_rows_runs_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    at: datetime,
    redacted_at: datetime,
    ended: bool,
    status: str,
) -> None:
    """`redact_version` marks the version first and scrubs the derived rows after: a
    version the copy holds marked, which no apply's audit row says ended, is scrubbed
    again, as a retry of `memory.redact` is."""
    entry = _redaction(at)

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mark = redacted_at.replace(tzinfo=None)
        return [
            {"mid": m, "version": v, "redacted_at": mark, "kept": 0} for m, v in params["pairs"]
        ]

    last = redacted_at + timedelta(minutes=1)
    done = [{"mid": entry["memory_id"], "version": 4, "last": last}] if ended else []
    ch = RecordingCH().on("FROM loom.audit_log", done).on("FROM loom.memory FINAL", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    import server.memory.store as memory_repo

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return SimpleNamespace(memory_id=memory_id, namespace="n", **_KEY, redacted_at=redacted_at)

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(at)}: {status}\n" in out or (
        status.startswith("skipped") and at < POINT and " v4 " not in out
    )
    assert copy.names() == (["redaction"] if status == "issued" else [])
    (read,) = copy.ch.statements("FROM loom.audit_log")
    pairs = [(entry["memory_id"], 4)]
    assert read.params == {"org": "o", "pairs": pairs, "exported": NOW.replace(tzinfo=None)}


class _Marks:
    """A copy's redaction marks and the apply's `memory.redact` rows, kept across applies,
    on a clock each apply moves on: a call marks the versions `scrubs` names with it at the
    clock's second, its copies those of its memory and the rest profile versions built
    from it, and one named in `failing` raises once it marked them."""

    def __init__(self, *versions: tuple[str, int]) -> None:
        self.now = NOW + timedelta(hours=1)
        self.marks: dict[tuple[str, int], datetime | None] = dict.fromkeys(versions)
        self.scrubs: dict[tuple[str, int], list[tuple[str, int]]] = {}
        self.failing: set[tuple[str, int]] = set()
        self.calls: list[tuple[str, int]] = []
        self.rows: list[dict[str, Any]] = []

    def copy(self, monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
        """The copy's reads and issuers, these marks and rows."""
        import server.memory.store as memory_repo
        from server.memory.app import curation
        from server.observability import audit

        ch = RecordingCH().on("FROM loom.audit_log", self.ended).on("FROM loom.memory FINAL", [])
        ch.on("memory_type = 'profile'", self.built_from)
        _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", self.versions)))

        async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
            if (at := (memory_id, version)) not in self.marks:
                return None
            return SimpleNamespace(
                memory_id=memory_id, namespace="n", **_KEY, redacted_at=self.marks[at]
            )

        async def redact(org: str, target: Any, version: int, **kwargs: Any) -> Any:
            named = (kwargs["memory_id"], version)
            self.calls.append(named)
            self.now += timedelta(seconds=1)
            for at in [named, *self.scrubs.get(named, [])]:
                if at == named or self.marks.get(at) is None:
                    self.marks[at] = self.now.replace(tzinfo=None)
            if named in self.failing:
                self.failing.discard(named)
                raise RuntimeError("the shared copies were not scrubbed")
            mark = self.now.replace(tzinfo=None)
            copies = tuple(v for m, v in self.scrubs.get(named, []) if m == named[0])
            return SimpleNamespace(redacted=True, refused_head=False, redacted_at=mark), copies

        async def emit(op: str, **kwargs: Any) -> str:
            subject = kwargs["subject"]
            ts = self.now + timedelta(milliseconds=1)
            self.rows.append({"mid": subject["memory_id"], "version": subject["version"], "ts": ts})
            return ""

        monkeypatch.setattr(memory_repo, "find_history_target", find)
        monkeypatch.setattr(curation, "redact_version_with_copies", redact)
        monkeypatch.setattr(audit, "emit_strict", emit)
        return ch

    def versions(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v, "redacted_at": self.marks[(m, v)], "kept": 0}
            for m, v in params["pairs"]
            if (m, v) in self.marks
        ]

    def built_from(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"mid": m, "version": v}
            for (mid, _), scrubs in self.scrubs.items()
            if mid == params["mid"]
            for m, v in scrubs
            if m != mid
        ]

    def ended(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        last: dict[tuple[str, int], datetime] = {}
        for r in self.rows:
            at = (r["mid"], r["version"])
            last[at] = max(last.get(at, r["ts"]), r["ts"])
        return [{"mid": m, "version": v, "last": t} for (m, v), t in last.items()]

    def apply(self, path: Path, ch: RecordingCH) -> int:
        self.now += timedelta(minutes=10)
        return _run(path, apply=True, ch=ch)


_PROFILE = "00000000-0000-0000-0000-0000000000f1"
WOULD = restore_carry.WOULD


@pytest.mark.parametrize("batch", [500, 1])
@pytest.mark.parametrize(
    "scrubbed", [(_redaction(AFTER)["memory_id"], 5), (_PROFILE, 9)], ids=["copy", "profile"]
)
def test_a_version_an_earlier_entrys_call_marked_is_ended_with_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    batch: int,
    scrubbed: tuple[str, int],
) -> None:
    """An apply's redaction of v4 marks a copy of its text on the key, or a profile
    version built from its memory, which the record holds as its own entry: the apply
    writes that version's row once it finds it marked, read in the same batch or a later
    one, and a second apply leaves both. The dry run tells a copy by its memory, hash and
    time, and lists the profile version as it would issue it."""
    monkeypatch.setattr(restore_carry, "_BATCH", batch)
    named = _redaction(AFTER)
    marks = _Marks((named["memory_id"], 4), scrubbed)
    marks.scrubs[(named["memory_id"], 4)] = [scrubbed]
    ch = marks.copy(monkeypatch)
    other = named | {"memory_id": scrubbed[0], "version": scrubbed[1]}
    path = _record(tmp_path, named, other)
    assert _run(path, apply=False, ch=ch) == 0
    copied = scrubbed[0] == named["memory_id"]
    listed = restore_carry.SCRUBBED_WITH if copied else WOULD
    assert f"v{scrubbed[1]} at {_iso(AFTER)}: {listed}\n" in capsys.readouterr().out
    assert marks.apply(path, ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: issued\n" in out
    assert f"v{scrubbed[1]} at {_iso(AFTER)}: skipped: scrubbed with an earlier entry's" in out
    assert marks.calls == [(named["memory_id"], 4)]
    assert {(r["mid"], r["version"]) for r in marks.rows} == {(named["memory_id"], 4), scrubbed}
    assert marks.apply(path, ch) == 0
    assert marks.calls == [(named["memory_id"], 4)]
    assert capsys.readouterr().out.count(": skipped: redacted in the copy") == 2


def test_a_redaction_that_failed_is_run_again_though_a_later_version_of_its_memory_ended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A version's row ends that version alone: the shared copies, decision records and
    announcements of a call are its version's. v4's call marks it and fails before them,
    v6's ends; a second apply runs v4 again, and leaves v6."""
    mid = _redaction(AFTER)["memory_id"]
    marks = _Marks((mid, 4), (mid, 6))
    marks.failing = {(mid, 4)}
    ch = marks.copy(monkeypatch)
    path = _record(tmp_path, _redaction(AFTER), _redaction(AFTER) | {"version": 6})
    assert marks.apply(path, ch) == 1
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: failed: RuntimeError" in out
    assert f"v6 at {_iso(AFTER)}: issued\n" in out
    assert marks.apply(path, ch) == 0
    assert marks.calls == [(mid, 4), (mid, 6), (mid, 4)]
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: issued\n" in out
    assert f"v6 at {_iso(AFTER)}: skipped: redacted in the copy\n" in out


def test_a_version_a_failed_call_marked_is_ended_and_the_call_runs_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """v4's call marks its copy v5 and fails before the derived rows: v5 is scrubbed by
    its own call, since only a version a call of this run returned is ended by it, and a
    second apply runs v4 again. Only a mark this run's own calls returned is this run's:
    the first apply's is later than the second's clock here, as on a host whose clock is
    behind."""
    mid = _redaction(AFTER)["memory_id"]
    marks = _Marks((mid, 4), (mid, 5))
    marks.scrubs[(mid, 4)] = [(mid, 5)]
    marks.failing = {(mid, 4)}
    ch = marks.copy(monkeypatch)
    path = _record(tmp_path, _redaction(AFTER), _redaction(AFTER) | {"version": 5})
    assert marks.apply(path, ch) == 1
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: failed: RuntimeError" in out
    assert f"v5 at {_iso(AFTER)}: issued\n" in out
    assert marks.apply(path, ch) == 0
    assert marks.calls == [(mid, 4), (mid, 5), (mid, 4)]
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: issued\n" in out
    assert f"v5 at {_iso(AFTER)}: skipped: redacted in the copy\n" in out


@pytest.mark.parametrize("namespace", ["m", "n"], ids=["another-namespace", "same-namespace"])
def test_a_mark_this_run_returned_ends_only_the_versions_its_call_scrubbed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    namespace: str,
) -> None:
    """A call ends the versions it scrubbed: its own, the copies on its key it returned and
    the profile versions built from its memory, not every version marked in its second.
    A first apply's failed calls left W's and X's marks; in a second apply, on a host
    whose clock is behind, W's call lands in the second of X's mark, in another namespace
    or in X's own, and X runs again."""
    w_mid, x_mid = "00000000-0000-0000-0000-0000000000b2", _redaction(AFTER)["memory_id"]
    marks = _Marks((w_mid, 2), (x_mid, 4))
    marks.failing = {(w_mid, 2), (x_mid, 4)}
    ch = marks.copy(monkeypatch)
    w = _redaction(AFTER) | {"namespace": namespace, "memory_id": w_mid, "version": 2}
    path = _record(tmp_path, w, _redaction(AFTER))
    assert marks.apply(path, ch) == 1
    x_mark = marks.marks[(x_mid, 4)]
    assert x_mark is not None
    marks.now = x_mark.replace(tzinfo=UTC) - timedelta(minutes=10, seconds=1)
    assert marks.apply(path, ch) == 0
    assert marks.marks[(w_mid, 2)] == x_mark
    assert marks.calls == [(w_mid, 2), (x_mid, 4), (w_mid, 2), (x_mid, 4)]


@pytest.mark.parametrize(
    ("sha", "mark", "listed"),
    [
        # A placeholder hash is every text's: no copy is told by it.
        ("0", None, "would issue"),
        # A version scrubbed again is reached by its own call.
        ("c" * 64, BEFORE, "would issue"),
        ("c" * 64, None, restore_carry.SCRUBBED_WITH),
    ],
)
def test_a_dry_run_lists_a_copy_only_by_a_real_hash_and_not_one_scrubbed_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sha: str,
    mark: datetime | None,
    listed: str,
) -> None:
    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        at = {4: None, 5: mark.replace(tzinfo=None) if mark else None}
        return [
            {"mid": m, "version": v, "redacted_at": at[v], "kept": 0} for m, v in params["pairs"]
        ]

    ch = RecordingCH().on("FROM loom.memory FINAL", []).on("AND (memory_id, version) IN", versions)
    copy = _Copy(monkeypatch, _copy(ch))
    named = _redaction(AFTER) | {"sha": sha}
    # v5's store redaction ended after the backup started: its scrub may have stopped.
    later = named | {"version": 5, "ended_at": _iso(AFTER)}
    assert _run(_record(tmp_path, named, later), apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(AFTER)}: would issue" in out
    assert f"v5 at {_iso(AFTER)}: {listed}\n" in out


def test_a_redaction_that_ended_after_the_point_by_the_stores_audit_runs_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A redaction marks its version first: one marked before the point that the store's
    audit row says ended after it may have left the derived rows unscrubbed in the copy."""
    import server.memory.store as memory_repo

    marked = BEFORE - timedelta(days=1)

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mark = marked.replace(tzinfo=None)
        return [
            {"mid": m, "version": v, "redacted_at": mark, "kept": 0} for m, v in params["pairs"]
        ]

    ch = RecordingCH().on("FROM loom.memory FINAL", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return SimpleNamespace(memory_id=memory_id, namespace="n", **_KEY, redacted_at=marked)

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    entry = _redaction(marked) | {"ended_at": _iso(AFTER)}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert copy.names() == ["redaction"]


def test_an_audit_row_that_is_not_written_fails_the_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The row says the redaction ended, and a second apply trusts it."""
    from server.observability import audit

    copy = _Copy(monkeypatch, _copy())

    async def unwritten(op: str, **_: Any) -> str:
        raise RuntimeError("audit insert refused")

    monkeypatch.setattr(audit, "emit_strict", unwritten)
    assert _run(_record(tmp_path, _redaction(AFTER)), apply=True, ch=copy.ch) == 1
    assert ": failed: RuntimeError" in capsys.readouterr().out


def test_an_imported_erasure_refusal_names_no_erasure_to_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An import's rows hold another deployment's erasure mapped onto this one: sending it
    here would erase what this store serves."""
    copy = _Copy(monkeypatch, _copy())
    imported = _refusal(AFTER) | {
        "scope_kind": "user_id",
        "scope_value": "u5",
        "source_class": "imported",
    }
    assert _run(_record(tmp_path, imported), apply=False, ch=copy.ch) == 0
    assert "an erasure of" not in capsys.readouterr().out


def test_a_grant_revoked_in_the_second_it_was_granted_is_revoked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The record carries only a revoked head: a copy's grant of that same second is it."""
    entry = _revoke(AFTER)
    copy = _Copy(
        monkeypatch,
        _copy(
            RecordingCH().on(
                "FROM loom.namespace_grants FINAL", _grants(AFTER.replace(tzinfo=None))
            )
        ),
    )
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert copy.names() == ["grants.revoke"]


@pytest.mark.parametrize("expired", [True, False])
def test_a_carried_revoke_of_a_grant_past_its_expiry_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    expired: bool,
) -> None:
    """The backup holds a grant with an expiry that the store revoked afterwards. Once the
    expiry has passed the grant admits nobody, so the entry is skipped, dry run included;
    before then it is revoked."""
    ends = datetime.now(UTC) + (timedelta(hours=-1) if expired else timedelta(hours=1))
    held = _grants(BEFORE.replace(tzinfo=None), expires_at=ends.replace(tzinfo=None))
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.namespace_grants FINAL", held)))
    record = _record(tmp_path, _revoke(AFTER))
    for apply in (False, True):
        assert _run(record, apply=apply, ch=copy.ch) == 0
        out = capsys.readouterr().out
        assert ("skipped: no live grant in the copy" in out) is expired, out
    assert [op for op, _ in copy.audits] == ([] if expired else ["grants.revoke"])


@pytest.mark.parametrize("held", ["lasting", "expired", "granted again", "revoked"])
def test_a_grant_the_store_ended_by_its_expiry_is_ended_where_the_copy_holds_it_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    held: str,
) -> None:
    """After the backup an admin gave a lasting grant an expiry, which passed: no revoke
    ended it, and the copy serves the lasting one again until the apply ends it. A copy that
    holds it with its expiry, or an account granted again since, has nothing to end."""
    granted, ended = BEFORE.replace(tzinfo=None), AFTER.replace(tzinfo=None)
    heads = {
        "lasting": _grants(granted),
        "expired": _grants(granted, expires_at=ended),
        "granted again": _grants(ended + timedelta(seconds=1)),
        "revoked": _grants(granted, revoked_at=ended),
    }
    copy = _Copy(
        monkeypatch, _copy(RecordingCH().on("FROM loom.namespace_grants FINAL", heads[held]))
    )
    record = _record(tmp_path, _revoke(AFTER))
    says = {
        "expired": ["skipped: no live grant in the copy"] * 2,
        "revoked": ["skipped: no live grant in the copy"] * 2,
        "granted again": ["skipped: granted again since that grant ended"] * 2,
        "lasting": [restore_carry.WOULD, restore_carry.ISSUED],
    }[held]
    for apply, line in zip((False, True), says, strict=True):
        assert _run(record, apply=apply, ch=copy.ch) == 0
        assert f"o/n carol at {_iso(AFTER)}: {line}\n" in capsys.readouterr().out
    assert copy.names() == (["grants.revoke"] if held == "lasting" else [])


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="no clickhouse binary on PATH",
)
def test_the_export_reads_the_grants_that_ended_by_a_revoke_or_by_their_expiry() -> None:
    """A row past its expiry keeps no revocation: read by `revoked_at` alone, it is left out
    of the record. A live grant, one whose expiry is to come among them, is no end."""
    from tests.unit import clickhouse_local

    grant = {"org": "o", "namespace": "n", "role": "writer", "granted_by": "ops"}
    ends = {
        "revoked": {"revoked_at": "2020-01-01 00:00:00"},
        "expired": {"expires_at": "2020-01-02 00:00:00"},
        "lasting": {},
        "to come": {"expires_at": "2100-01-01 00:00:00"},
    }
    setup = [
        clickhouse_local.ddl("namespace_grants"),
        *(
            _insert("namespace_grants", json.dumps(grant | {"subject": s} | e))
            for s, e in ends.items()
        ),
    ]
    got = clickhouse_local.run(setup, restore_carry._ENDED_GRANTS)
    assert [(r["subject"], r["ended_at"]) for r in got] == [
        ("revoked", "2020-01-01 00:00:00"),
        ("expired", "2020-01-02 00:00:00"),
    ]


@pytest.mark.parametrize("answer", ["no row", "last admin"])
def test_a_revoke_that_takes_no_grant_of_the_copy_is_not_called_issued(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    """The copy held the grant live when the batch was read. One whose expiry passed before
    its own read under the claim is skipped; one refused for the namespace's last admin
    still admits, and the apply fails it."""
    from server.core.errors import PreconditionFailedError
    from server.identity.app import grants

    granted = _grants(BEFORE.replace(tzinfo=None))
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.namespace_grants FINAL", granted)))

    async def revoke(input_obj: Any) -> bool:
        if answer == "last admin":
            raise PreconditionFailedError("'carol' is the only admin of 'n'")
        return False

    monkeypatch.setattr(grants, "revoke_stored_grant", revoke)
    refused = answer == "last admin"
    assert _run(_record(tmp_path, _revoke(AFTER)), apply=True, ch=copy.ch) == int(refused)
    out = capsys.readouterr().out
    assert ("skipped: no live grant in the copy" in out) is not refused
    assert (
        "failed: the copy holds no other admin of the namespace whose grant does" in out
    ) is refused
    assert copy.audits == []


@pytest.mark.parametrize("admins", [1, 2])
def test_the_grant_the_apply_ends_is_refused_for_the_last_admin(
    monkeypatch: pytest.MonkeyPatch, admins: int
) -> None:
    """Ending one stored row checks the namespace's admins as `grants.revoke` does: the only
    admin's stays, and one of two goes."""
    from contextlib import nullcontext

    from server.core.errors import PreconditionFailedError
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants
    from server.identity.store import grants as grants_repo

    written: list[dict[str, Any]] = []

    async def find(*_: Any, **__: Any) -> Any:
        return grants_repo.GrantState.from_row(
            {"role": "admin", "status": "active", "granted_by": "ops"}
        )

    async def count(*_: Any, **__: Any) -> int:
        return admins

    async def insert(row: dict[str, Any], **_: Any) -> None:
        written.append(row)

    monkeypatch.setattr(grants, "admins_change", lambda *_: nullcontext())
    monkeypatch.setattr(grants, "grant_change", lambda *_: nullcontext())
    monkeypatch.setattr(grants_repo, "find_any_grant", find)
    monkeypatch.setattr(grants_repo, "count_active_admins", count)
    monkeypatch.setattr(grants_repo, "insert_row", insert)
    revoke = GrantsRevokeInput(org="o", namespace="n", subject="carol")
    if admins == 1:
        with pytest.raises(PreconditionFailedError, match="last admin"):
            asyncio.run(grants.revoke_stored_grant(revoke))
    else:
        assert asyncio.run(grants.revoke_stored_grant(revoke))
    assert len(written) == admins - 1


@pytest.mark.parametrize(
    "ended", [["carol@example.com"], ["carol"], ["carol", "carol@example.com"]]
)
def test_the_apply_ends_the_grants_the_record_names_and_no_other_of_their_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ended: list[str],
) -> None:
    """The copy still ties an account to its address, with a grant under each. In the store
    the account was unlinked and one of the two revoked, or both were: the apply ends those
    the record names, never the other, which `grants.revoke` would take by the copy's
    directory."""
    from contextlib import nullcontext

    from server.auth import aliases
    from server.identity.app import grants
    from server.identity.store import grants as grants_repo

    stored = grants.revoke_stored_grant
    account = ["carol", "carol@example.com"]
    granted = BEFORE.replace(tzinfo=None)
    revoked: dict[str, datetime] = {}

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"org": o, "namespace": n, "subject": s, "granted_at": granted}
            | {"revoked_at": revoked.get(s), "expires_at": None}
            for o, n, s in params["keys"]
        ]

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.namespace_grants FINAL", heads)))

    async def find(org: str, namespace: str, subject: str, **_: Any) -> Any:
        if subject not in account or subject in revoked:
            return None
        return grants_repo.GrantState.from_row(
            {"role": "writer", "status": "active", "granted_by": "ops"}
        )

    async def insert(row: dict[str, Any], **_: Any) -> None:
        revoked[row["subject"]] = row["revoked_at"]

    async def tied(org: str, subject: str, **_: Any) -> list[str]:
        return account

    monkeypatch.setattr(grants, "revoke_stored_grant", stored)
    monkeypatch.setattr(grants, "admins_change", lambda *_: nullcontext())
    monkeypatch.setattr(grants, "grant_change", lambda *_: nullcontext())
    monkeypatch.setattr(grants_repo, "find_any_grant", find)
    monkeypatch.setattr(grants_repo, "insert_row", insert)
    monkeypatch.setattr(aliases, "verified_spellings", tied)
    record = _record(tmp_path, *(_revoke(AFTER) | {"subject": s} for s in ended))
    assert _run(record, apply=False, ch=copy.ch) == 0
    assert revoked == {}
    out = capsys.readouterr().out
    assert [s for s in account if f"o/n {s} at" in out] == sorted(ended)
    assert _run(record, apply=True, ch=copy.ch) == 0
    assert sorted(revoked) == sorted(ended)
    assert capsys.readouterr().out.count(": issued\n") == len(ended)
    assert [op for op, _ in copy.audits] == ["grants.revoke"] * len(ended)
    # A second apply finds them ended.
    assert _run(record, apply=True, ch=copy.ch) == 0
    assert capsys.readouterr().out.count("skipped: no live grant in the copy") == len(ended)


def test_a_second_apply_leaves_the_redactions_an_apply_ended_in_every_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The apply's audit rows are read for each org of a batch, and each org's versions
    are matched to its own."""
    marked = NOW + timedelta(minutes=1)

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mark = marked.replace(tzinfo=None)
        return [
            {"mid": m, "version": v, "redacted_at": mark, "kept": 0} for m, v in params["pairs"]
        ]

    other = "00000000-0000-0000-0000-0000000000a2"
    ids = {"o": _redaction(AFTER)["memory_id"], "p": other}

    def ended(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": ids[params["org"]], "version": 4, "last": marked + timedelta(seconds=2)}]

    ch = RecordingCH().on("FROM loom.audit_log", ended).on("FROM loom.memory FINAL", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    second = _redaction(AFTER) | {"org": "p", "memory_id": other}
    path = _record(tmp_path, _redaction(AFTER), second)
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert copy.names() == []
    assert capsys.readouterr().out.count(": skipped: redacted in the copy") == 2


def test_a_version_that_became_the_copys_head_since_it_was_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.memory.app import curation

    copy = _Copy(monkeypatch, _copy())

    async def refused(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["scrub_head"] is False
        return SimpleNamespace(redacted=False, refused_head=True), ()

    monkeypatch.setattr(curation, "redact_version_with_copies", refused)
    assert _run(_record(tmp_path, _redaction(AFTER)), apply=True, ch=copy.ch) == 1
    assert "failed: the version is the copy's head since it was read" in capsys.readouterr().out


@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize("marked", [False, True])
def test_a_copy_s_head_is_scrubbed_by_its_own_mark_and_gets_a_missing_history_row(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    marked: bool,
    history: bool,
) -> None:
    """A backup copies its tables one after another: the copy can hold a live head whose
    history row it lacks. The store replaced that version and redacted it, so the head is
    scrubbed in place; it is read by its own mark, and one that holds the store's mark,
    which ended before the backup, is redacted in the copy. Either way a head without its
    history row gets it, marked, which a later export reads the mark from once a write
    replaced the head (`_REDACTIONS`); one that holds it gets none."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    ended = BEFORE - timedelta(hours=1)
    redacted_at = ended.replace(tzinfo=None) if marked else None

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        head = {"served": '"approved"', "redacted_at": redacted_at} | _NOTHING_BESIDE
        return [{"mid": m, "version": v} | head for m, v in params["pairs"]]

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [
            {"mid": m, "version": v, "redacted_at": redacted_at, "kept": 0}
            for m, v in params["pairs"]
        ]
        return rows if history else []

    ch = RecordingCH().on("FROM loom.memory FINAL", heads)
    copy = _Copy(monkeypatch, _copy(ch.on("FROM loom.memory_versions FINAL", versions)))
    scrubbed: list[dict[str, Any]] = []

    async def redact(*args: Any, **kwargs: Any) -> Any:
        scrubbed.append(kwargs)
        return SimpleNamespace(redacted=True, refused_head=False), ()

    kept: list[tuple[Any, ...]] = []

    async def target(org: str, memory_id: str, version: int, **_: Any) -> Any:
        at = NOW if marked else None
        return SimpleNamespace(memory_id=memory_id, namespace="n", redacted_at=at, **_KEY)

    async def keep(key: Any, memory_id: str, version: int, **_: Any) -> None:
        kept.append((*key, memory_id, version))

    monkeypatch.setattr(curation, "redact_version_with_copies", redact)
    monkeypatch.setattr(memory_repo, "find_history_target", target)
    monkeypatch.setattr(memory_repo, "keep_history_row", keep)
    entry = _redaction(AFTER) | {"ended_at": _iso(ended)}
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0 and kept == []
    capsys.readouterr()
    assert _run(path, apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    if marked:
        assert scrubbed == [] and ": skipped: redacted in the copy\n" in out
    else:
        (kwargs,) = scrubbed
        assert kwargs["scrub_head"] is True and ": issued\n" in out
    assert kept == ([] if history else [("o", "n", *_KEY.values(), entry["memory_id"], 4)])


@pytest.mark.parametrize("history", [False, True])
def test_a_kept_head_without_its_history_row_gets_one_once_cleared(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    history: bool,
) -> None:
    """A head the apply keeps with what it clears beside the value, whose history row the
    copy lacks, gets that row once cleared, so a later export reads the head from it after
    a write replaced the head (`_KEPT_HEADS`); a run again after one that stopped before
    it writes it too. One the copy holds the row of gets none."""
    import server.memory.store as memory_repo

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # The copy's head holds a quote until the apply clears it.
        beside = {"holds_quotes": int(not cleared), "holds_terms": 0, "terms": ""}
        head = {"served": '"text"', "redacted_at": None, "quotes": "q" * 64} | beside
        return [{"mid": m, "version": v} | head for m, v in params["pairs"]]

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [
            {"mid": m, "version": v, "redacted_at": None, "kept": 0} for m, v in params["pairs"]
        ]
        return rows if history else []

    def ended(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mid, last = _redaction(AFTER)["memory_id"], NOW + timedelta(minutes=1)
        return [{"mid": mid, "version": 4, "last": last}] if copy.audits else []

    ch = RecordingCH().on("FROM loom.memory FINAL", heads).on("FROM loom.audit_log", ended)
    copy = _Copy(monkeypatch, _copy(ch.on("FROM loom.memory_versions FINAL", versions)))
    kept: list[tuple[Any, ...]] = []
    cleared: list[dict[str, Any]] = []

    async def target(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return SimpleNamespace(
            memory_id=memory_id,
            namespace="n",
            redacted_at=None,
            **_KEY,
            memory_type="semantic",
            tags=[],
        )

    async def scrub(key: Any, memory_id: str, version: int, **kwargs: Any) -> int:
        cleared.append(kwargs)
        return 1

    async def keep(key: Any, memory_id: str, version: int, **_: Any) -> None:
        kept.append((*key, memory_id, version))

    async def nothing(*_: Any, **__: Any) -> Any:
        return 0

    monkeypatch.setattr(memory_repo, "find_history_target", target)
    monkeypatch.setattr(memory_repo, "scrub_beside_value", scrub)
    monkeypatch.setattr(memory_repo, "keep_history_row", keep)
    monkeypatch.setattr(memory_repo, "kind_records", nothing)
    for name in (
        "delete_llm_response_cache_by_key",
        "delete_code_answers_by_key",
        "delete_ask_precedents_by_key",
    ):
        monkeypatch.setattr(memory_repo, name, nothing)
    entry = _redaction(AFTER) | {"head_keeps": 1, "head_quotes": "p" * 64}
    path = _record(tmp_path, entry)
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert "issued, its value kept" in capsys.readouterr().out
    assert cleared == [{"quotes": True, "terms": False, "ch": copy.ch}]
    key = ("o", "n", *_KEY.values(), entry["memory_id"], 4)
    assert kept == ([] if history else [key])
    # A run again after one that stopped before the row: its audit row says the head is
    # cleared, and nothing is left to clear.
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert "skipped: the copy's head, whose text" in capsys.readouterr().out
    assert len(cleared) == 1 and kept == ([] if history else [key, key])


# --------------------------------------------------------------------------- the SQL


_M, _N, _P = (f"00000000-0000-0000-0000-00000000c0{i}" for i in ("01", "02", "03"))


def _version_row(ns: str, key: str, mid: str, version: int, sha: str, **cols: Any) -> str:
    named = {"org": "o", "namespace": ns, "agent": "a", "user_id": "u", "session_id": "-"}
    row = named | {"memory_key": key, "memory_type": "semantic", "memory_id": mid}
    row |= {"version": version, "value": json.dumps(f"text {sha[0]}"), "content_sha256": sha}
    return json.dumps(row | cols)


def _insert(table: str, row: str) -> str:
    cols = ", ".join(json.loads(row))
    return f"INSERT INTO loom.{table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${row}$$)"


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_tombstone_its_value_s_refusal_alone_matched_needs_a_call_that_asked_for_it() -> None:
    """On clickhouse-local, against the tables as schema.sql has them. The backup held
    A=alpha with no expiry; A then took beta, which expired, and under the same identity
    B=beta was written and removed: only B's removal recorded a refusal, of beta, which
    names no key and no time ties to one. A is unproven however B went: by `memory.delete`,
    whose audit row names B and proves it; by `memory.delete_version`, a sweep or an apply,
    whose marks name their own removal; or with B's versions gone from the history, so
    that A's is the one tombstone of the value. A `memory.clear` of the identity's user, or
    of its agent, or of any user (`*`), whose row after a tombstone names its second and
    its version, or the one below, proves it, as the clear wrote it; one of another user,
    one before the tombstone, one whose row names another second, as an expiry while the
    clear ran has, or a version further below, as a later write's tombstone has, and an
    older build's, whose row names neither, do not. A delete call under the tombstone's own
    agent and session proves it when its audit row names no answer, as an older build's
    does, and an apply's own row none. A call whose row names its answer proves the
    tombstone whose version, agent and session it names, its own included, and none when
    it wrote none. Any other call whose row names no row proves none. The row of a request
    to forget, sent under any agent and session, names the row it removed; one whose delete
    it could not confirm proves none, its own identity's included."""
    from server.core.hashing import sha256_value
    from server.memory.domain.delete_marks import (
        DELETE_VERSION_TRACE,
        RESTORE_CARRY_TRACE,
        WITHDRAW_VERSION_TRACE,
    )
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
    from server.observability.audit import audit_row
    from tests.unit import clickhouse_local

    alpha, beta = sha256_value("alpha"), sha256_value("beta")
    expired, removed = "2026-01-01 00:00:00", "2026-01-01 00:10:00"
    ids = iter(str(uuid.UUID(int=i)) for i in range(1, 100))
    # The second key's removal, by the agent whose tombstones they are.
    removals = {
        "a": {},
        "b": {"source_trace": f"{DELETE_VERSION_TRACE}1"},
        "c": {"expire_reason": f"{SWEEP_REASON_PREFIX}p-1"},
        "d": {
            "source_trace": f"{RESTORE_CARRY_TRACE}2026-01-02T00:00:00+00:00@2/1/semantic:2:{DELETED_AT}"
        },
        "e": None,  # B's versions left the history
    }
    versions = []
    refusal = {"org": "o", "namespace": "n", "user_id": "u", "session_id": "-"}
    refusal |= {"scope_kind": "identity", "scope_value": "n", "actor": "human:a"}
    refusal |= {"kind": "value", "units": 0, "digest": beta, "created_at": removed}
    refusals = [json.dumps(refusal | {"agent": agent}) for agent in removals]
    refusals += [json.dumps(refusal | {"agent": a, "user_id": "w"}) for a in ("g", "h")]
    for agent, marks in removals.items():
        mid, other = next(ids), next(ids)
        versions += [
            _version_row("n", "A", mid, 1, alpha, agent=agent),
            _version_row("n", "A", mid, 2, beta, agent=agent),
            _version_row("n", "A", mid, 3, beta, agent=agent, tombstoned_at=expired),
        ]
        if marks is not None:
            versions.append(_version_row("n", "B", other, 1, beta, agent=agent))
            row = {"tombstoned_at": removed, **marks}
            versions.append(_version_row("n", "B", other, 2, beta, agent=agent, **row))
    # Cleared, under user w: L by a clear of agent h; a clear of user v, and one of w
    # before the tombstones, prove nothing.
    for agent, key in (("g", "K"), ("h", "L"), ("g", "M")):
        at = {"tombstoned_at": removed, "user_id": "w"}
        versions.append(_version_row("n", key, next(ids), 2, beta, agent=agent, **at))
    # Under user x the calls' rows name no answer. P of agent p in session s1 expired a
    # second after agent q in s2 tombstoned its own P, and before q's call recorded: it
    # is unproven, as are R, which q's call may have found under p, V2, which a call of
    # any agent in any session may have, and V, of p in s9, which only an apply's own row
    # names. S, which p's own call deleted, is proven; so is Q, of the hooks' agent h,
    # by the clear of agent h. T, of agent k under user y, went with a clear of agent k
    # for any user. Y of agent c2: a clear of user '' and agent c2 is not one of every user.
    in_s1 = {"user_id": "x", "session_id": "s1", "tombstoned_at": expired}
    versions.append(
        _version_row("n", "P", next(ids), 2, beta, agent="p", **in_s1 | {"tombstoned_at": removed})
    )
    q_own = {"user_id": "x", "session_id": "s2", "tombstoned_at": "2026-01-01 00:09:59"}
    versions.append(_version_row("n", "P", next(ids), 2, alpha, agent="q", **q_own))
    for key in ("R", "V2", "S", "Q"):
        agent = "h" if key == "Q" else "p"
        versions.append(_version_row("n", key, next(ids), 2, beta, agent=agent, **in_s1))
    in_s9 = in_s1 | {"session_id": "s9"}
    versions.append(_version_row("n", "V", next(ids), 2, beta, agent="p", **in_s9))
    # W, which p withdrew in s1, refuses no text: no delete of the record, though beta's
    # refusal of p's identity matches its value.
    withdrawn = in_s1 | {"tombstoned_at": removed, "source_trace": f"{WITHDRAW_VERSION_TRACE}2"}
    versions.append(_version_row("n", "W", next(ids), 2, beta, agent="p", **withdrawn))
    in_y = {"user_id": "x", "tombstoned_at": expired}
    versions.append(_version_row("n", "Y", next(ids), 2, beta, agent="c2", **in_y))
    t = {"user_id": "y", "tombstoned_at": removed}
    versions.append(_version_row("n", "T", next(ids), 2, beta, agent="k", **t))
    for agent, session in (("p", "s1"), ("p", "s9"), ("h", "s1"), ("c2", "-")):
        refusals.append(
            json.dumps(refusal | {"agent": agent, "user_id": "x", "session_id": session})
        )
    refusals += [json.dumps(refusal | {"agent": "k", "user_id": "y"})]
    # Under user x5 the calls' rows name their answer: q's delete of O removed nothing,
    # its delete of O2 removed p's, though j's went a second before, and of O3 another
    # version. Its delete of O4 removed its own row, whose version p's expiry shares after
    # a clear, and of O5 a row of p's in another session; its row of O6 names a version
    # and no row. p's own delete of O7 removed version 9, below the version 12 that expired
    # after it, and its own of O8 removed nothing: neither proves p's tombstone.
    x5 = {"user_id": "x5", "session_id": "s1"}
    refusals += [json.dumps(refusal | x5 | {"agent": "p"})]
    versions.append(
        _version_row("n", "O", next(ids), 2, beta, agent="p", tombstoned_at=expired, **x5)
    )
    for key in ("O2", "O3", "O4", "O5", "O6", "O8", "O9", "O10"):
        versions.append(
            _version_row("n", key, next(ids), 2, beta, agent="p", tombstoned_at=removed, **x5)
        )
    versions.append(
        _version_row("n", "O7", next(ids), 12, beta, agent="p", tombstoned_at=removed, **x5)
    )
    j5 = x5 | {"tombstoned_at": "2026-01-01 00:09:59"}
    versions.append(_version_row("n", "O2", next(ids), 5, alpha, agent="j", **j5))
    q5 = j5 | {"session_id": "s2"}
    versions.append(_version_row("n", "O4", next(ids), 2, alpha, agent="q", **q5))

    def call(event: str, at: str, **subject: Any) -> str:
        when = datetime.fromisoformat(at).replace(tzinfo=UTC)
        row = audit_row(event, "o", "n", "human:a", {"org": "o", "namespace": "n", **subject})
        return _insert("audit_log", json.dumps(row | {"ts": when.isoformat()}, default=str))

    def removed_by(agent: str = "", session: str = "") -> dict[str, str]:
        return {"removed_agent": agent, "removed_session_id": session}

    def stamped(at: str, version: int = 2) -> dict[str, str]:
        """What a clear's row names of its tombstones: their second and version."""
        second = int(datetime.fromisoformat(at).replace(tzinfo=UTC).timestamp())
        return {"tombstoned_at": str(second), "version": str(version)}

    later = "2026-01-01 00:10:01"
    x = {"agent": "q", "user_id": "x", "session_id": "s2"}
    audits = [
        call("memory.delete", later, agent="a", user_id="u", session_id="-", memory_key="B"),
        call("memory.clear", later, user_id="v", agent=None, **stamped(removed)),
        call("memory.clear", later, user_id=None, agent="h", **stamped(removed)),
        call("memory.clear", later, user_id=None, agent="h", **stamped(expired)),
        call("memory.clear", "2026-01-01 00:05:00", user_id="w", agent=None, **stamped(removed)),
        call("memory.delete", later, **x, memory_key="P"),
        call("memory.delete", later, **x, memory_key="R"),
        call("memory.delete", later, agent="*", user_id="x", session_id="-", memory_key="V2"),
        call("memory.delete", later, agent="p", user_id="x", session_id="s1", memory_key="S"),
        call("memory.delete", later, **x, memory_key="Q"),
        # An apply's own row of a delete proves nothing: its tombstones are marked.
        call(
            "memory.delete",
            later,
            agent="p",
            user_id="x",
            session_id="s9",
            memory_key="V",
            restore_carry=True,
        ),
        *(
            call("memory.delete", later, **x | {"user_id": "x5"}, memory_key=key, **answer)
            for key, answer in (
                ("O", {"tombstoned": False, "version": "7", **removed_by()}),
                ("O2", {"tombstoned": True, "version": "2", **removed_by("p", "s1")}),
                ("O3", {"tombstoned": True, "version": "9", **removed_by("p", "s1")}),
                ("O4", {"tombstoned": True, "version": "2", **removed_by("q", "s2")}),
                ("O5", {"tombstoned": True, "version": "2", **removed_by("p", "s9")}),
                ("O6", {"tombstoned": True, "version": "2"}),
            )
        ),
        *(
            call("memory.delete", later, agent="p", **x5, memory_key=key, **answer)
            for key, answer in (
                ("O7", {"tombstoned": True, "version": "9", **removed_by("p", "s1")}),
                ("O8", {"tombstoned": False, "version": "2", **removed_by()}),
            )
        ),
        # What `pipeline._audit_forgotten` writes: O9 went, O10's delete failed.
        *(
            call("memory.delete", later, **who, memory_key=key, via="memory.set_from_messages", **m)
            for key, who, m in (
                (
                    "O9",
                    {"agent": "*", "user_id": "x5", "session_id": "-"},
                    {"tombstoned": True, "version": "2", **removed_by("p", "s1")},
                ),
                ("O10", {"agent": "p", **x5}, {"outcome": "unconfirmed"}),
            )
        ),
        call("memory.clear", later, user_id="", agent="c2", **stamped(expired)),
        call("memory.clear", later, user_id="*", agent="k", **stamped(removed, 1)),
    ]
    setup = [clickhouse_local.ddl(t) for t in ("memory_versions", "memory_refusals")]
    setup += [clickhouse_local.ddl("audit_log")]
    setup += [_insert("memory_versions", r) for r in versions]
    setup += [_insert("memory_refusals", r) for r in refusals]

    class Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            return clickhouse_local.run(setup + audits, sql, params or {})

    def unproven() -> list[tuple[str, str]]:
        marks = {"org": "o", "sweep": SWEEP_REASON_PREFIX, "carried": RESTORE_CARRY_TRACE}
        marks["withdrawn"] = WITHDRAW_VERSION_TRACE
        rows = clickhouse_local.run(setup, restore_carry._DELETES, marks)

        async def entries() -> list[dict[str, Any]]:
            async def stream() -> AsyncIterator[dict[str, Any]]:
                for r in rows:
                    yield r

            return [e async for e in restore_carry._proofs(Local(), "o", stream())]

        got = asyncio.run(entries())
        assert len(got) == len(rows)
        return sorted((e["agent"], e["memory_key"]) for e in got if e.get("unproven"))

    every_a = [(agent, "A") for agent in removals]
    others = [("c2", "Y"), ("p", "O"), ("p", "O3"), ("p", "O4"), ("p", "O5"), ("p", "O6")]
    others += [("p", "O7"), ("p", "O8"), ("p", "O10")]
    others += [("p", "P"), ("p", "R"), ("p", "V"), ("p", "V2")]
    assert unproven() == sorted([*every_a, ("g", "K"), ("g", "M"), *others])
    # Clears of user w from after the tombstones: an older build's row, one whose
    # tombstones carry another second, and one whose version is further below, prove none.
    audits.append(call("memory.clear", later, user_id="w", agent=None))
    audits.append(call("memory.clear", later, user_id="w", agent=None, **stamped(expired)))
    audits.append(call("memory.clear", later, user_id="w", agent=None, **stamped(removed, 0)))
    assert unproven() == sorted([*every_a, ("g", "K"), ("g", "M"), *others])
    # One that wrote them proves K and M.
    audits.append(call("memory.clear", later, user_id="w", agent=None, **stamped(removed)))
    assert unproven() == sorted([*every_a, *others])


def test_a_redacted_tombstone_no_refusal_holds_is_a_delete_only_when_a_call_names_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A redaction scrubs a deleted value's tombstone and keeps its hash, which no refusal
    holds when the store served the value in another spelling: the tombstone is read as a
    delete only when a call's row names its version, agent and session. A call whose row
    names no answer, as an older build's does, and a clear name none, and a tombstone none
    names is left out, not recorded unproven; one such a call or clear may have asked for
    is named on standard error."""
    at = datetime(2026, 1, 1, tzinfo=UTC)

    def tombstone(key: str, version: int) -> dict[str, Any]:
        return {
            "namespace": "n",
            "agent": "a",
            "user_id": "u",
            "session_id": "-",
            "memory_key": key,
            "memory_id": f"m-{key}",
            "version": version,
            "swept": "",
            "tombstoned_at": at,
            "source_trace": "",
            "memory_type": "semantic",
            "named_only": True,
        }

    def calls(key: str, *made: tuple[Any, ...]) -> dict[str, Any]:
        who = {"namespace": "n", "user_id": "u", "agent": "a", "session_id": "-"}
        return who | {"memory_key": key, "calls": list(made)}

    later = at + timedelta(seconds=1)
    ch = RecordingCH()
    ch.on(
        "event_type = 'memory.delete'",
        [
            calls("named", (later, True, True, "7", "a", "-")),
            calls("unanswered", (later, False, False, "0", "", "")),
            calls("another", (later, True, True, "9", "a", "-")),
        ],
    )
    ch.on(
        "event_type = 'memory.clear'",
        [
            {
                "namespace": "n",
                "user_id": "*",
                "agent": "*",
                "calls": [(later, int(at.timestamp()), 7)],
            }
        ],
    )
    page = [tombstone(k, 7) for k in ("named", "unanswered", "another", "cleared")]
    entries = asyncio.run(restore_carry._proved(ch, "o", page))
    assert [(e["memory_key"], e.get("unproven")) for e in entries] == [("named", None)]
    assert "named_only" not in entries[0]
    told = capsys.readouterr().err
    assert all(f"o/n m-{k} v7: " in told for k in ("unanswered", "another", "cleared"))


def test_a_tombstone_only_a_clear_asked_for_removed_no_type(tmp_path: Path) -> None:
    """A clear tombstones the rows of its scope and their search rows alone
    (`bulk_tombstone_scope`): a tombstone a clear's row proves names no type it removed,
    so its carry retires no chunk, record, run or summary, while one a delete call proves
    names its own type. An apply's tombstone of a key only clears removed names none in
    its trace, and an export of the applied copy reads it back so."""
    from server.memory.domain import delete_marks

    at = datetime(2026, 1, 1, tzinfo=UTC)
    later = at + timedelta(seconds=1)

    def tombstone(key: str, agent: str) -> dict[str, Any]:
        return {
            "namespace": "n",
            "agent": agent,
            "user_id": "u",
            "session_id": "-",
            "memory_key": key,
            "memory_id": f"m-{key}",
            "version": 7,
            "swept": "",
            "tombstoned_at": at,
            "source_trace": "",
            "memory_type": "procedural",
        }

    who = {"namespace": "n", "user_id": "u", "agent": "b", "session_id": "-"}
    ch = RecordingCH()
    ch.on(
        "event_type = 'memory.delete'",
        [who | {"memory_key": "deleted", "calls": [(later, True, True, "7", "b", "-")]}],
    )
    clear = {"namespace": "n", "user_id": "*", "agent": "a"}
    ch.on("event_type = 'memory.clear'", [clear | {"calls": [(later, int(at.timestamp()), 7)]}])
    page = [tombstone("cleared", "a"), tombstone("deleted", "b")]
    entries = asyncio.run(restore_carry._proved(ch, "o", page))
    assert [(e["memory_key"], e.get("removed_types")) for e in entries] == [
        ("cleared", []),
        ("deleted", None),
    ]
    assert [restore_carry._removed_types(e) for e in entries] == [
        {},
        {"procedural": Removed(7, at.replace(tzinfo=None))},
    ]
    trace = delete_marks.restore_carry_trace(_iso(NOW), 7, None, 3, {})
    again = tombstone("cleared", "a") | {"source_trace": trace}
    (entry,) = asyncio.run(restore_carry._proved(RecordingCH(), "o", [again]))
    assert entry["removed_types"] == [] and entry["at"] == _iso(at)
    assert "unproven" not in entry


def test_the_rows_derived_from_a_shadow_s_key_are_read_where_its_delete_left_them() -> None:
    """A row under a derived shadow writes its kind's record and its procedure's runs
    under the key's target, and a summary built from the key may be stored under either
    name: the batch's read of what the copy may hold of a deleted row under the shadow
    reads its records and runs under the target and the summaries under both names, and
    finds the target's record its writer wrote below the delete."""
    at = datetime(2026, 1, 1)
    writer = {"agent": "a", "user_id": "u1", "session_id": "-", "memory_key": "k"}
    ch = RecordingCH()
    ch.on("AS lowest FROM loom.memory_embeddings", [])
    ch.on("parent_memory_key AS memory_key", [])
    ch.on("AS lowest FROM loom.memory_records", [{"namespace": "n", **writer, "lowest": 5}])
    ch.on("FROM loom.procedure_runs", [])
    ch.on("FROM loom.memory FINAL ARRAY JOIN", [])
    e = _delete(AFTER, "k", 10) | {"namespace": "n~derived", "memory_type": "decision"}
    types = {"decision": Removed(10, at), "procedural": Removed(10, at)}
    bound = restore_carry._Bound(10, False, at, types)
    held, _, _ = asyncio.run(restore_carry._derived_held(SimpleNamespace(ch=ch), [(e, bound)]))
    assert held == {restore_carry._entry_at(e)}
    asked = {
        table: [tuple(k) for k in c.params[name]]
        for c in ch.calls
        for table, name in (
            ("loom.memory_records", "keys"),
            ("loom.procedure_runs", "keys"),
            ("ARRAY JOIN", "keys"),
        )
        if table in c.sql
    }
    assert asked == {
        "loom.memory_records": [("n", "k")],
        "loom.procedure_runs": [("n", "k")],
        "ARRAY JOIN": [("n", "src:k"), ("n~derived", "src:k")],
    }


@pytest.mark.parametrize("namespace", ["n", "n~derived"])
@pytest.mark.parametrize("cleared", [True, False])
def test_a_carried_delete_closes_a_sweep_s_records_under_the_key_s_target(
    monkeypatch: pytest.MonkeyPatch, namespace: str, cleared: bool
) -> None:
    """A delete and a blacklist sweep close a kind's records under the key's target,
    whichever name the row is stored under (`tombstone_cascade_by_ids`): so does the carry
    of either, each schema once, below the last that removed a row of it, whether clears and
    sweeps alone removed the key (`cleared`) or a delete did too."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers
    from server.memory.domain.record_kinds import KINDS
    from server.memory.store.rows import MemoryRow

    at = datetime(2026, 1, 1)
    closed: list[tuple[str, str, int]] = []

    async def close(org: str, name: str, key: str, writer: Any, **kw: Any) -> int:
        closed.append((name, kw["schema"], kw["version"]))
        return 0

    async def nothing(*a: Any, **kw: Any) -> int:
        return 0

    monkeypatch.setattr(memory_repo, "close_writer_records", close)
    monkeypatch.setattr(memory_repo, "tombstone_embeddings_for_key", nothing)
    monkeypatch.setattr(handlers, "_retire_searched", nothing)
    writer = {"agent": "a", "user_id": "u", "session_id": "-"}
    row = MemoryRow.model_construct(
        org="o", namespace=namespace, **writer, memory_key="k", memory_type="decision"
    )
    types = {} if cleared else {"decision": Removed(7, at)}
    swept = {"decision": Removed(9, at), "requirement": Removed(8, at)}
    if cleared:
        carry = handlers._carried_retire(
            row, version=10, trace=None, before=at, types=types, cleared=True, swept=swept
        )
    else:
        carry = handlers._retire_followers(
            row, version=10, op="memory.delete", carried=(10, at), types=types, swept=swept
        )
    asyncio.run(carry)
    schemas = {KINDS["decision"].schema: 9, KINDS["requirement"].schema: 8}
    assert sorted(closed) == sorted(("n", schema, below) for schema, below in schemas.items())


def test_a_delete_call_proves_its_tombstone_under_the_derived_shadow() -> None:
    """A memory.delete names the target and tombstones the version it is served under the
    target or its derived shadow, and its audit row is the target's: the export asks for
    the target's calls of a shadow's tombstone, which one proves. A clear tombstones under
    the name it names alone, so the target's clear proves no shadow's tombstone."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    later = at + timedelta(seconds=1)

    def tombstone(key: str) -> dict[str, Any]:
        return {
            "namespace": "n~derived",
            "agent": "a",
            "user_id": "u",
            "session_id": "-",
            "memory_key": key,
            "memory_id": f"m-{key}",
            "version": 7,
            "swept": "",
            "tombstoned_at": at,
            "source_trace": "",
            "memory_type": "semantic",
        }

    who = {"namespace": "n", "user_id": "u", "agent": "a", "session_id": "-"}
    ch = RecordingCH()
    ch.on(
        "event_type = 'memory.delete'",
        [who | {"memory_key": "deleted", "calls": [(later, True, True, "7", "a", "-")]}],
    )
    clear = {"namespace": "n", "user_id": "*", "agent": "*"}
    ch.on("event_type = 'memory.clear'", [clear | {"calls": [(later, int(at.timestamp()), 7)]}])
    entries = asyncio.run(restore_carry._proved(ch, "o", [tombstone("deleted"), tombstone("c")]))
    assert [(e["memory_key"], e.get("unproven")) for e in entries] == [
        ("deleted", None),
        ("c", True),
    ]
    (asked,) = [c for c in ch.calls if "event_type = 'memory.delete'" in c.sql]
    assert asked.params["keys"] == [("n", "u", "c"), ("n", "u", "deleted")]


def test_a_delete_call_proves_the_kept_version_it_names_whatever_user_it_named() -> None:
    """A kept version is filed under its person's user, which the call that deletes it need
    not name: its audit row names the tombstone as the row it answered with, or as the kept
    one beside it. Each proves that version's tombstone; a call that names another version,
    an apply's, and a version no label keeps prove none, and neither does one that names
    another user prove an ordinary tombstone beside the kept one it names."""
    from tests.unit import clickhouse_local

    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("no clickhouse binary on PATH")
    at, later = datetime(2026, 1, 1, tzinfo=UTC), "2026-01-01 00:00:01"
    answers = {
        "beside": {"version": "5", "removed_agent": "a", "removed_session_id": "-"}
        | {"kept_version": "7", "kept_agent": "a", "kept_session_id": "-"},
        "alone": {"version": "7", "removed_agent": "a", "removed_session_id": "-"},
        "another": {"version": "8", "removed_agent": "a", "removed_session_id": "-"},
        "applied": {"version": "7", "removed_agent": "a", "removed_session_id": "-"}
        | {"restore_carry": True},
        "plain": {"version": "7", "removed_agent": "a", "removed_session_id": "-"},
    }
    rows = [
        {"org": "o", "namespace": "n", "ts": later, "event_type": "memory.delete"}
        | {"subject": json.dumps({"memory_key": k, "user_id": "-", "tombstoned": True} | a)}
        for k, a in answers.items()
    ]
    setup = [
        clickhouse_local.ddl("audit_log"),
        *(_insert("audit_log", json.dumps(r)) for r in rows),
    ]

    class Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            return clickhouse_local.run(setup, sql, params)

    def tombstone(key: str) -> dict[str, Any]:
        row = {"namespace": "n~derived", "agent": "a", "user_id": "Ana", "session_id": "-"}
        row |= {"memory_key": key, "memory_id": f"m-{key}", "version": 7, "swept": ""}
        row |= {"tombstoned_at": at, "source_trace": "", "memory_type": "semantic"}
        return row | {"input_namespaces": [] if key == "plain" else ["user:ana#kept"]}

    other = {"namespace": "n", "user_id": "Other", "memory_id": "m-other", "input_namespaces": []}
    page = [*(tombstone(k) for k in answers), tombstone("alone") | other]
    entries = asyncio.run(restore_carry._proved(Local(), "o", page))
    assert {e["memory_id"]: e.get("unproven", False) for e in entries} == {
        "m-beside": False,
        "m-alone": False,
        "m-another": True,
        "m-applied": True,
        "m-plain": True,
        "m-other": True,
    }


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_open_sessions_read_names_a_start_no_receipt_of_its_session_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On clickhouse-local, against audit_log as schema.sql has it. A start's own receipt
    closes it, and so does a later request's of its session, however the request spelled
    the scope, from 7 days after the start on, when the started saga deletes no more; an
    earlier one, one before then, or another org's does not, and another scope's start is
    no session's. A run again writes another start, which only its own receipt after it
    closes, or another request's from 7 days after it. A start that names its run is
    closed by that run's receipt, by its failed row once a receipt names a census more than
    the clocks' skew after that row, or by a receipt the apply wrote in its own process
    after it, and by no other run's receipt, whatever its census: a run paused after its
    start may delete after that census. One that names no run, an older build's, is closed
    by a receipt that names none no later than its census, or by one whose census is later
    than the start by more than the clocks' skew. A start row as a request writes it is read
    the same way."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.erasure.app.ledger_reads import CENSUS_AFTER_START_S
    from server.erasure.domain.ledger_sql import SESSION_RUN_DAYS
    from server.observability.audit import audit_row
    from tests.unit import clickhouse_local

    def scope(session: str) -> str:
        return json.dumps({"namespace": "n", "session_id": session})

    def audit(
        event: str,
        erasure_id: str,
        at: str,
        session: str,
        org: str = "o",
        kind: str = "session",
        value: str | None = None,
        actor: str = "human:a",
        **more: Any,
    ) -> str:
        shown = value or scope(session)
        subject = {"erasure_id": erasure_id, "scope_type": kind, "scope_value": shown, **more}
        when = datetime.fromisoformat(at).replace(tzinfo=UTC)
        row = audit_row(event, org, "n", actor, subject, ts=when)
        return _insert("audit_log", json.dumps(row | {"ts": at}, default=str))

    applier = f"{erasure_ledger.APPLY_ACTOR_PREFIX}x"
    own = {"actor": applier, "restore_carry": True}  # an apply's, in its own process
    setup = [
        clickhouse_local.ddl("audit_log"),
        # Completed, with its receipt.
        audit("erasure.started", "e-1", "2026-01-01 00:00:00", "s1"),
        audit("erasure.completed", "e-1", "2026-01-01 00:00:05", "s1"),
        # No receipt.
        audit("erasure.started", "e-2", "2026-01-01 00:01:00", "s2"),
        # Only an earlier erasure of the session completed.
        audit("erasure.completed", "e-0", "2026-01-01 00:01:30", "s3"),
        audit("erasure.started", "e-3", "2026-01-01 00:02:00", "s3"),
        # Closed by a later request of the same session.
        audit("erasure.started", "e-4", "2026-01-01 00:03:00", "s4"),
        audit("erasure.completed", "e-5", "2026-01-09 00:00:00", "s4"),
        # Another org's receipt of the same scope.
        audit("erasure.started", "e-6", "2026-01-01 00:04:00", "s5"),
        audit("erasure.completed", "e-7", "2026-01-01 00:04:05", "s5", org="p"),
        audit("erasure.started", "e-8", "2026-01-01 00:05:00", "s6", kind="user_id"),
        # Closed by a later request that spelled the scope otherwise.
        audit("erasure.started", "e-9", "2026-01-01 00:06:00", "s7"),
        audit(
            "erasure.completed",
            "e-10",
            "2026-01-09 00:00:00",
            "s7",
            value='{"session_id":"s7","namespace":"n"}',
        ),
        # Another request of the session completed while the started saga may still run
        # and delete after its receipt: not closed, though its own receipt follows.
        audit("erasure.started", "e-14", "2026-01-01 00:08:00", "s10"),
        audit("erasure.completed", "e-15", "2026-01-02 00:00:00", "s10"),
        audit("erasure.completed", "e-16", "2026-01-08 00:07:59", "s10"),
        # Its own receipt closes it, however soon.
        audit("erasure.started", "e-17", "2026-01-01 00:09:00", "s11"),
        audit("erasure.completed", "e-17", "2026-01-01 00:09:01", "s11"),
        # Another org's start of the same id is not closed by this org's receipt.
        audit("erasure.started", "e-17", "2026-01-01 00:10:00", "s11", org="p"),
        # Run again after its receipt, as after a completed row that failed: the run's
        # start is closed only by a receipt after it.
        audit("erasure.started", "e-18", "2026-01-01 00:11:00", "s12"),
        audit("erasure.completed", "e-18", "2026-01-01 00:11:05", "s12"),
        audit("erasure.started", "e-18", "2026-01-01 00:20:00", "s12"),
        audit("erasure.started", "e-19", "2026-01-01 00:12:00", "s13"),
        audit("erasure.completed", "e-19", "2026-01-01 00:12:05", "s13"),
        audit("erasure.started", "e-19", "2026-01-01 00:21:00", "s13"),
        audit("erasure.completed", "e-19", "2026-01-01 00:21:05", "s13"),
        # Run again 30 days on, as an apply's rerun lets it: another request's receipt 8
        # days after the first start, before that run, closes neither; one 7 days after
        # the last start closes it.
        audit("erasure.started", "e-20", "2026-01-01 00:30:00", "s14"),
        audit("erasure.completed", "e-21", "2026-01-09 00:30:00", "s14"),
        audit("erasure.started", "e-20", "2026-01-31 00:30:00", "s14"),
        audit("erasure.started", "e-22", "2026-01-01 00:31:00", "s15"),
        audit("erasure.started", "e-22", "2026-01-31 00:31:00", "s15"),
        audit("erasure.completed", "e-23", "2026-02-07 00:31:00", "s15"),
        # Two runs: a's census at 00:00, b's start at 00:12, which deletes a turn written
        # since and stops, then a's receipt at 00:20.
        audit("erasure.started", "e-24", "2026-01-02 00:00:00", "s16", run="a"),
        audit("erasure.started", "e-24", "2026-01-02 00:00:12", "s16", run="b"),
        audit(
            "erasure.completed",
            "e-24",
            "2026-01-02 00:00:20",
            "s16",
            run="a",
            verified_at="2026-01-02T00:00:00+00:00",
        ),
        # The same, then a run c whose census is more than the skew after b's start: b,
        # paused, may delete after it.
        audit("erasure.started", "e-25", "2026-01-02 00:00:00", "s17", run="a"),
        audit("erasure.started", "e-25", "2026-01-02 00:00:12", "s17", run="b"),
        audit(
            "erasure.completed",
            "e-25",
            "2026-01-02 00:00:20",
            "s17",
            run="a",
            verified_at="2026-01-02T00:00:00+00:00",
        ),
        audit("erasure.started", "e-25", "2026-01-02 00:01:00", "s17", run="c"),
        audit(
            "erasure.completed",
            "e-25",
            "2026-01-02 00:01:20",
            "s17",
            run="c",
            verified_at="2026-01-02T00:01:14+00:00",
        ),
        # c's census within the skew of b's start does not close it.
        audit("erasure.started", "e-26", "2026-01-02 00:00:12", "s18", run="b"),
        audit("erasure.started", "e-26", "2026-01-02 00:00:30", "s18", run="c"),
        audit(
            "erasure.completed",
            "e-26",
            "2026-01-02 00:00:40",
            "s18",
            run="c",
            verified_at="2026-01-02T00:01:12+00:00",
        ),
        # An apply's receipt, written in its own process, closes the backup's starts,
        # which a stopped process wrote, whatever its census, and not one after it.
        audit("erasure.started", "e-27", "2026-01-02 00:00:00", "s19", run="a"),
        audit(
            "erasure.completed",
            "e-27",
            "2026-01-03 00:00:00",
            "s19",
            **own,
            run="",
            verified_at="2026-01-01T00:00:05+00:00",
        ),
        audit("erasure.started", "e-28", "2026-01-03 00:00:10", "s20", run="a"),
        audit(
            "erasure.completed",
            "e-28",
            "2026-01-03 00:00:00",
            "s20",
            **own,
            run="",
            verified_at="2026-01-03T00:00:05+00:00",
        ),
        # So does its rerun's, which names a run of its own.
        audit("erasure.started", "e-32", "2026-01-02 00:00:00", "s24", run="a"),
        audit("erasure.started", "e-32", "2026-01-03 00:00:00", "s24", run="z", actor=applier),
        audit(
            "erasure.completed",
            "e-32",
            "2026-01-03 00:00:05",
            "s24",
            **own,
            run="z",
            verified_at="2026-01-03T00:00:02+00:00",
        ),
        # A receipt under the apply's actor that the recovery worker wrote, beside the
        # deployment, does not close it; nor does another receipt that names no run.
        audit("erasure.started", "e-33", "2026-01-02 00:00:00", "s25", run="a"),
        audit(
            "erasure.completed",
            "e-33",
            "2026-01-03 00:00:00",
            "s25",
            actor=applier,
            run="",
            verified_at="2026-01-02T12:00:00+00:00",
        ),
        audit("erasure.started", "e-30", "2026-01-02 00:00:00", "s22", run="a"),
        audit(
            "erasure.completed",
            "e-30",
            "2026-01-03 00:00:00",
            "s22",
            run="",
            verified_at="2026-01-02T12:00:00+00:00",
        ),
        # The request's run fails and writes its failed row; the recovery worker's run
        # completes, its census more than the skew after that row: what the failed run
        # deleted is in the record.
        audit("erasure.started", "e-29", "2026-01-02 00:00:00", "s21", run="e-29"),
        audit("erasure.failed", "e-29", "2026-01-02 00:00:03", "s21", run="e-29"),
        audit("erasure.started", "e-29", "2026-01-02 00:10:00", "s21", run="r"),
        audit(
            "erasure.completed",
            "e-29",
            "2026-01-02 00:10:05",
            "s21",
            run="r",
            verified_at="2026-01-02T00:10:01+00:00",
        ),
        # A failed row that no receipt follows, as when every receipt failed until the
        # worker abandoned the saga, or one whose census is within the skew of it.
        audit("erasure.started", "e-34", "2026-01-02 00:00:00", "s26", run="e-34"),
        audit("erasure.failed", "e-34", "2026-01-02 00:00:03", "s26", run="e-34"),
        audit("erasure.started", "e-35", "2026-01-02 00:00:00", "s27", run="e-35"),
        audit("erasure.failed", "e-35", "2026-01-02 00:00:03", "s27", run="e-35"),
        audit("erasure.started", "e-35", "2026-01-02 00:00:30", "s27", run="r"),
        audit(
            "erasure.completed",
            "e-35",
            "2026-01-02 00:01:05",
            "s27",
            run="r",
            verified_at="2026-01-02T00:01:00+00:00",
        ),
        # The request's run stopped before its failed row, or another run's failed row:
        # its start stays open.
        audit("erasure.started", "e-31", "2026-01-02 00:00:00", "s23", run="e-31"),
        audit("erasure.failed", "e-31", "2026-01-02 00:00:03", "s23", run="q"),
        audit("erasure.started", "e-31", "2026-01-02 00:10:00", "s23", run="r"),
        audit(
            "erasure.completed",
            "e-31",
            "2026-01-02 00:10:05",
            "s23",
            run="r",
            verified_at="2026-01-02T00:10:01+00:00",
        ),
    ]
    setup.append(audit("erasure.started", "e-11", "2025-12-01 00:00:00", "s8"))
    # Written by the request's own writer, in another spelling; closed by a receipt.
    written: dict[str, Any] = {}

    async def emit(**kwargs: Any) -> str:
        written.update(kwargs)
        return ""

    monkeypatch.setattr(saga.audit, "emit_strict", emit)
    value = '{"session_id":"s9","namespace":"n"}'
    request = ErasureRequestInput(org="o", scope_type="session", scope_value=value, requester="r")
    asyncio.run(saga.audit_started(request, {"actor": "human:a"}, "e-12", "e-12", strict=True))  # type: ignore[arg-type]
    row = audit_row("erasure.started", "o", written["namespace"], "human:a", written["subject"])
    setup.append(_insert("audit_log", json.dumps(row | {"ts": "2026-01-01 00:07:00"}, default=str)))
    setup.append(audit("erasure.completed", "e-13", "2026-01-08 00:07:00", "s9"))
    # e-11 is older: its receipt may have left.
    bounds = {"run_days": SESSION_RUN_DAYS, "skew": CENSUS_AFTER_START_S}
    since = {"since": datetime(2025, 12, 2), **bounds}
    rows = clickhouse_local.run(setup, restore_carry._SESSIONS_OPEN, since)
    got = [(r["id"], r["org"], r["scope_value"], r["started_at"][:19]) for r in rows]
    assert sorted(got, key=lambda g: (g[3], g[0])) == [
        ("e-2", "o", scope("s2"), "2026-01-01 00:01:00"),
        ("e-3", "o", scope("s3"), "2026-01-01 00:02:00"),
        ("e-6", "o", scope("s5"), "2026-01-01 00:04:00"),
        ("e-14", "o", scope("s10"), "2026-01-01 00:08:00"),
        ("e-17", "p", scope("s11"), "2026-01-01 00:10:00"),
        ("e-18", "o", scope("s12"), "2026-01-01 00:11:00"),
        ("e-20", "o", scope("s14"), "2026-01-01 00:30:00"),
        ("e-24", "o", scope("s16"), "2026-01-02 00:00:00"),
        ("e-25", "o", scope("s17"), "2026-01-02 00:00:00"),
        ("e-30", "o", scope("s22"), "2026-01-02 00:00:00"),
        ("e-31", "o", scope("s23"), "2026-01-02 00:00:00"),
        ("e-33", "o", scope("s25"), "2026-01-02 00:00:00"),
        ("e-34", "o", scope("s26"), "2026-01-02 00:00:00"),
        ("e-35", "o", scope("s27"), "2026-01-02 00:00:00"),
        ("e-26", "o", scope("s18"), "2026-01-02 00:00:12"),
        ("e-28", "o", scope("s20"), "2026-01-03 00:00:10"),
    ]
    named = ("e-24", "e-25", "e-26", "e-31", "e-33", "e-34", "e-35")
    assert all(r["run_open"] for r in rows if r["id"] in named)
    assert not any(r["run_open"] for r in rows if r["id"] in ("e-2", "e-3", "e-18"))
    (again,) = [r for r in rows if r["id"] == "e-20"]
    assert again["last_started"][:19] == "2026-01-31 00:30:00"
    older = clickhouse_local.run(
        setup,
        restore_carry._SESSIONS_OPEN,
        {"since": datetime(1970, 1, 1), **bounds},
    )
    assert [r["id"] for r in older][0] == "e-11"


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_best_effort_beat_is_of_any_older_build_or_the_receipts_migration() -> None:
    """On clickhouse-local, against instances as schema.sql has it (on MergeTree: the engine
    has no Keeper) and the migrations ledger, `_receipts_from` itself. Every build before
    the receipts' migration wrote a saga's receipt best effort, 1.4's and a session build's
    alike, and its last beat sets the bound whenever it beat, with the time it may have
    run on after it; this build's does not. When this build's first process applied that
    migration is the bound when it is later, as it is: only an older build ran before it,
    one before 176 kept only its own beats an hour old, and one that ran on after it beat
    after it."""
    from server.core import instances
    from server.erasure.app.saga import RECEIPTS_MIGRATION
    from server.erasure.domain.scopes import SESSION_ERASURE_MIGRATION
    from tests.unit import clickhouse_local

    keeper = "ENGINE = KeeperMap('/loom/instances')\nPRIMARY KEY instance_id"
    table = clickhouse_local.ddl("instances")
    assert keeper in table
    ledger = [
        table.replace(keeper, "ENGINE = MergeTree ORDER BY instance_id"),
        *clickhouse_local.migration("000_migrations.sql"),
    ]
    after = _after_beat(instances)

    def applied(at: str) -> str:
        row = {"filename": f"{RECEIPTS_MIGRATION:03d}_erasure_receipts.sql", "applied_at": at}
        return _insert("_migrations", json.dumps(row))

    def beat(instance: str, schema: int, at: str) -> str:
        row = {"instance_id": instance, "schema_version": schema, "heartbeat_at": at}
        return _insert("instances", json.dumps(row))

    def bound(*setup: str, beat: bool = True, commands: datetime | None = EPOCH) -> Any:
        ch = clickhouse_local.LocalCH(*ledger, *setup)
        at = asyncio.run(restore_carry._receipts_from(ch, commands))
        return at if at is None else at - (after if beat else timedelta())

    def exactly(at: datetime, want: str) -> bool:  # the beat's own time, to the millisecond
        return at == datetime.fromisoformat(want).replace(tzinfo=UTC)

    this = beat("i-n", RECEIPTS_MIGRATION, "2026-01-09 00:00:00.000")
    assert exactly(bound(this), "1970-01-01 00:00:00")
    old = beat("i-14", 119, "2026-01-01 00:00:00.000")
    assert exactly(bound(old, this), "2026-01-01 00:00:00")
    session_build = beat("i-210", SESSION_ERASURE_MIGRATION + 5, "2026-01-03 12:00:00.123")
    assert exactly(bound(old, session_build, this), "2026-01-03 12:00:00.123")
    migrated = applied("2026-01-02 00:00:00")
    assert exactly(bound(migrated, old, this, beat=False), "2026-01-02 00:00:00")
    assert exactly(bound(migrated, old, session_build, this), "2026-01-03 12:00:00.123")
    # A command of an older build beats into no row: once one of its processes beat, the
    # operator names when the last stopped, which is the bound when it is later.
    assert bound(old, this, commands=None) is None
    assert exactly(bound(this, commands=None), "1970-01-01 00:00:00")
    stopped = datetime(2026, 1, 5, tzinfo=UTC)
    assert bound(migrated, old, this, beat=False, commands=stopped) == stopped


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_session_receipts_read_keeps_the_last_run_of_each_id() -> None:
    """On clickhouse-local, against audit_log as schema.sql has it. A completed row that
    failed after a session saga's receipt, or an apply's rerun, runs the saga again, which
    deletes the turns written since and writes another receipt under its id: the last
    stands, with the requester the first names. Its request time is the earliest any
    receipt names, beside its first receipt's time: an older build's names none, and a
    later run's names the request's, or an apply's own time. Its census time is the latest
    of any run's: a run the recovery worker took over may write its receipt last. One an
    older build wrote names none, and neither does a saga that has one."""
    from server.observability.audit import audit_row
    from tests.unit import clickhouse_local

    scope = json.dumps({"namespace": "n", "session_id": "s1"})

    def receipt(
        erasure_id: str,
        at: str,
        asked: str,
        requester: str = "u1",
        kind: str = "session",
        verified: str = "",
    ) -> str:
        subject = {"erasure_id": erasure_id, "scope_type": kind, "scope_value": scope}
        subject |= {"requester": requester} | ({"requested_at": asked} if asked else {})
        subject |= {"verified_at": verified or None} if asked else {}
        when = datetime.fromisoformat(at).replace(tzinfo=UTC)
        row = audit_row("erasure.completed", "o", "n", "human:a", subject, ts=when)
        return _insert("audit_log", json.dumps(row | {"ts": at}, default=str))

    setup = [
        clickhouse_local.ddl("audit_log"),
        receipt(
            "e-1",
            "2026-01-01 00:00:05",
            "2025-12-28T09:00:00+00:00",
            verified="2026-01-01T00:00:04.500000+00:00",
        ),
        receipt(
            "e-1",
            "2026-01-02 00:00:00",
            "2026-01-02T00:00:00+00:00",
            "restore-carry",
            verified="2026-01-01T23:59:58+00:00",
        ),
        receipt("e-2", "2026-01-01 00:10:00", ""),
        receipt("e-3", "2026-01-01 00:20:00", "", kind="user_id"),
        # The run that took over writes its receipt first, the paused one after it.
        receipt(
            "e-4",
            "2026-01-03 10:00:00",
            "2026-01-03T09:00:00+00:00",
            verified="2026-01-03T09:59:00+00:00",
        ),
        receipt(
            "e-4",
            "2026-01-03 10:05:00",
            "2026-01-03T09:00:00+00:00",
            verified="2026-01-03T09:50:00+00:00",
        ),
        receipt(
            "e-5",
            "2026-01-04 10:00:00",
            "2026-01-04T09:00:00+00:00",
            verified="2026-01-04T09:59:00+00:00",
        ),
        receipt("e-5", "2026-01-04 10:05:00", ""),
        # An older build's run, then this build's recovery run of the saga.
        receipt("e-6", "2026-01-05 10:00:00", ""),
        receipt(
            "e-6",
            "2026-01-05 11:00:00",
            "2026-01-05T09:30:00+00:00",
            verified="2026-01-05T10:59:00+00:00",
        ),
        receipt("e-7", "2026-01-06 10:00:00", ""),
        receipt("e-7", "2026-01-06 12:00:00", ""),
        # An apply's rerun, then a run of the saga's own checkpoint in the copy.
        receipt("e-8", "2026-01-07 10:00:00", "2026-01-07T09:55:00+00:00", "restore-carry"),
        receipt("e-8", "2026-01-07 11:00:00", "2026-01-07T08:00:00+00:00"),
    ]
    rows = clickhouse_local.run(setup, restore_carry._SESSION_ERASURES)
    got = [
        (
            r["id"],
            r["requester"],
            (r["requested_at"] or "")[:19],
            r["first_at"][:19],
            r["completed_at"][:19],
            r["verified_at"],
        )
        for r in rows
    ]
    assert got == [
        ("e-2", "u1", "", "2026-01-01 00:10:00", "2026-01-01 00:10:00", None),
        (
            "e-1",
            "u1",
            "2025-12-28 09:00:00",
            "2026-01-01 00:00:05",
            "2026-01-02 00:00:00",
            "2026-01-01 23:59:58.000000",
        ),
        (
            "e-4",
            "u1",
            "2026-01-03 09:00:00",
            "2026-01-03 10:00:00",
            "2026-01-03 10:05:00",
            "2026-01-03 09:59:00.000000",
        ),
        (
            "e-5",
            "u1",
            "2026-01-04 09:00:00",
            "2026-01-04 10:00:00",
            "2026-01-04 10:05:00",
            None,
        ),
        ("e-6", "u1", "2026-01-05 09:30:00", "2026-01-05 10:00:00", "2026-01-05 11:00:00", None),
        ("e-7", "u1", "", "2026-01-06 10:00:00", "2026-01-06 12:00:00", None),
        (
            "e-8",
            "restore-carry",
            "2026-01-07 08:00:00",
            "2026-01-07 10:00:00",
            "2026-01-07 11:00:00",
            None,
        ),
    ]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_session_receipts_read_names_the_latest_start_of_a_run_they_name() -> None:
    """On clickhouse-local, against audit_log as schema.sql has it. Each run of a session
    saga writes its start before its steps, and its receipt names the run: the read names
    the latest start of a run a receipt of the saga names, which deleted from then on. A
    start no receipt names (a run that never completed, or another saga's run of the same
    id) counts for nothing, and a saga whose receipts name no run (an older build's, an
    apply's) names none."""
    from server.observability.audit import audit_row
    from tests.unit import clickhouse_local

    scope = json.dumps({"namespace": "n", "session_id": "s1"})

    def audit(event: str, erasure_id: str, at: str, run: str, **more: Any) -> str:
        subject = {"erasure_id": erasure_id, "scope_type": "session", "scope_value": scope}
        subject |= {"requester": "u1", "run": run, **more}
        when = datetime.fromisoformat(at).replace(tzinfo=UTC)
        row = audit_row(event, "o", "n", "human:a", subject, ts=when)
        return _insert("audit_log", json.dumps(row | {"ts": at}, default=str))

    def done(erasure_id: str, at: str, run: str, **more: Any) -> str:
        census = {"verified_at": at.replace(" ", "T") + "+00:00"}
        return audit("erasure.completed", erasure_id, at, run, **census, **more)

    setup = [
        clickhouse_local.ddl("audit_log"),
        audit("erasure.started", "e-1", "2026-01-01 00:00:00", "r1"),
        done("e-1", "2026-01-01 00:00:05", "r1"),
        audit("erasure.started", "e-1", "2026-01-01 00:01:00", "r2"),
        done("e-1", "2026-01-01 00:01:10", "r2"),
        audit("erasure.started", "e-1", "2026-01-01 00:02:00", "r3"),  # never completed
        audit("erasure.started", "e-2", "2026-01-01 00:00:30", "r1"),
        done("e-2", "2026-01-01 00:00:40", ""),  # an older build's receipt
        done("e-3", "2026-01-01 00:00:50", "r9"),
        audit("erasure.started", "e-4", "2026-01-01 00:00:45", "r9"),
        done("e-5", "2026-01-01 00:03:00", "", restore_carry=True),
    ]
    rows = clickhouse_local.run(setup, restore_carry._SESSION_ERASURES)
    got = {r["id"]: (r["run_from"] or "")[:19] for r in rows}
    assert got == {"e-1": "2026-01-01 00:01:00", "e-2": "", "e-3": "", "e-5": ""}


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_redactions_read_names_the_head_of_their_key_and_the_call_that_ended_them() -> None:
    """On clickhouse-local, against the tables as schema.sql has them.

    M's first version, redacted, is on ns1/k, whose head copies its text. Namespaces
    restored from ns1 hold M under their k too, rewritten since: the head is the key's,
    not another key's of the memory. N's v10 was redacted with its copy v11 under one
    mark, by the call whose row names v10; a no-op call's row names N's live head, one
    from before the mark names v10, and v13 holds a later mark no row ends. P, a profile
    version a redaction of another memory marked, has no row of its own."""
    from server.memory.domain.expire_reasons import (
        ANONYMIZED_REASON,
        ANONYMIZED_SHA,
        ANONYMIZED_VALUE,
    )
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    s, t = "a" * 64, "b" * 64
    mark = "2026-01-01 00:00:00"
    redacted = {"redacted_at": mark, "redaction_reason": "leak|human:erin"}
    restored = [f"ns{i}" for i in range(2, 6)]
    later = {"redacted_at": "2026-01-01 00:10:00", "redaction_reason": "leak|human:erin"}
    versions = [
        _version_row("ns1", "k", _M, 1, s, **redacted),
        _version_row("ns1", "k", _M, 2, s),
        *(_version_row(ns, "k", _M, 3 + i, t) for i, ns in enumerate(restored)),
        _version_row("ns1", "k2", _N, 10, s, **redacted),
        _version_row("ns1", "k2", _N, 11, s, **redacted),
        _version_row("ns1", "k2", _N, 13, s, **later),
        _version_row("ns1", "k2", _N, 14, t),
        _version_row("ns1", "profile", _P, 20, t, **redacted),
    ]
    heads = [
        *(_version_row(ns, "k", _M, 3 + i, t) for i, ns in enumerate(restored)),
        _version_row("ns1", "k", _M, 2, s),
        _version_row("ns1", "k2", _N, 14, t),
    ]

    def audit(ts: str, mid: str, version: int) -> str:
        subject = json.dumps({"memory_id": mid, "version": version})
        row = {"ts": ts, "event_type": "memory.redact", "org": "o", "namespace": "ns1"}
        return json.dumps(row | {"actor": "x", "subject": subject, "request_id": ""})

    rows = [
        audit("2026-01-01 00:00:03.000", _M.upper(), 1),
        audit("2026-01-01 00:00:05.000", _N, 10),
        audit("2026-01-01 00:00:02.000", _N, 14),
        audit("2025-12-31 23:59:00.000", _N, 10),
    ]
    setup = [clickhouse_local.ddl(t) for t in ("memory", "memory_versions", "audit_log")]
    setup += [_insert("memory_versions", r) for r in versions]
    setup += [_insert("memory", r) for r in heads]
    setup += [_insert("audit_log", r) for r in rows]
    sql = restore_carry._REDACTIONS.format(
        served=SERVED_VALUE,
        quotes=redaction.QUOTES_DIGEST,
        terms=redaction.TERMS_DIGEST,
        ends=restore_carry._REDACTION_ENDS,
    )
    params = {
        "org": "o",
        "anonymized": ANONYMIZED_REASON,
        "anonymized_sha": ANONYMIZED_SHA,
        "anonymized_value": json.dumps(ANONYMIZED_VALUE),
        "by_max": REDACTED_BY_MAX,
        "reason_max": REASON_MAX,
    }
    # Each version joins one head, its key's, before a row of it is kept.
    joined = clickhouse_local.run(setup, sql.replace(" LIMIT 1 BY memory_id, version", ""), params)
    assert [r["head_sha"] for r in joined if int(r["version"]) == 1] == [s]
    got = clickhouse_local.run(setup, sql, params)
    by = {int(r["version"]): r for r in got}
    assert sorted(by) == [1, 10, 11, 13, 20]
    assert (by[1]["head_sha"], json.loads(by[1]["head_served"])) == (s, "text a")
    assert (by[1]["ended"], by[1]["ended_at"]) == (1, "2026-01-01 00:00:03.000")
    assert by[10]["head_sha"] == t
    for v in (10, 11):
        assert (by[v]["ended"], by[v]["ended_at"]) == (1, "2026-01-01 00:00:05.000")
    assert (by[13]["ended"], by[13]["ended_at"]) == (0, "1970-01-01 00:00:00.000")
    assert (by[20]["ended"], by[20]["head_sha"], by[20]["head_served"]) == (0, "", "")
    assert len(by[1]["head_quotes"]) == len(by[1]["head_terms"]) == 64
    assert by[20]["head_quotes"] == by[20]["head_terms"] == ""

    # An apply's own rows, by version, the memory id as ClickHouse spells it.
    carried = json.dumps({"memory_id": _N.upper(), "version": 11, "restore_carry": True})
    other = json.dumps({"memory_id": _N, "version": 10})
    applied = [
        json.dumps({"ts": f"2026-01-02 00:00:0{i}.000", "event_type": "memory.redact"} | row)
        for i, row in enumerate(
            {"org": "o", "namespace": "ns1", "actor": "x", "subject": subject, "request_id": ""}
            for subject in (carried, carried, other)
        )
    ]
    setup = [clickhouse_local.ddl("audit_log")] + [_insert("audit_log", r) for r in applied]
    pairs = [(_N, 10), (_N, 11)]
    params = {"org": "o", "exported": datetime(2026, 1, 1, 12), "pairs": pairs}
    got = clickhouse_local.run(setup, restore_carry._REDACTED_BY_APPLY, params)
    assert got == [{"mid": _N, "version": 11, "last": "2026-01-02 00:00:01.000"}]
    # Only the versions a read names.
    got = clickhouse_local.run(
        setup, restore_carry._REDACTED_BY_APPLY, params | {"pairs": [(_N, 10)]}
    )
    assert got == []


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_key_moved_to_a_live_row_is_kept_through_its_redacted_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On clickhouse-local, the export's entries of an identity with a point refusal of
    another value. k6 v2 was moved to k6-new, a live row, and then redacted, which scrubbed
    the move's tombstone too: a backup from before the move holds k6 v2 as the only copy
    of the text the store serves at k6-new. The export carries no delete of k6, and the
    redaction of v2 compares a copy's head with k6-new, which serves its text: the copy
    keeps the value. k7 moved to a row whose redirect, which a later move left, was deleted
    since: the later move's destination is live, and the same holds. k8 moved to a row
    deleted since, and k9 was a duplicate the writer deleted, whose version below names
    the same canonical: their redactions have no head that serves the text, and scrub a
    copy's. So does k10's, which moved to a row the writer deleted as a duplicate of a
    live row that serves another text. A fresh row took k11 after it moved to a live row,
    and k12's destination after it moved on to a live row: the store's heads hold no row
    of the moved memory at either key, whose last row the history keeps, and the copy
    keeps the value too."""
    from server.core import ch_stream
    from server.memory.domain.redaction_lineage import REDACTED_VALUE
    from tests.unit import clickhouse_local

    async def stream(ch: Any, sql: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        for row in await ch.query_all(sql, params=params):
            yield row

    monkeypatch.setattr(ch_stream, "stream_rows", stream)
    s, dest = "a" * 64, str(uuid.UUID(int=66))
    hop, last, gone = str(uuid.UUID(int=67)), str(uuid.UUID(int=68)), str(uuid.UUID(int=69))
    m7, m8, m9 = (str(uuid.UUID(int=i)) for i in (77, 78, 79))
    mark = {"redacted_at": "2026-01-02 00:00:00", "redaction_reason": "leak|human:erin"}

    def moved_off(key: str, mid: str, to: str, **more: Any) -> str:
        tombstone = {"tombstoned_at": "2026-01-01 00:00:00", "duplicate_of": to}
        row = _version_row("ns1", key, mid, 3, "0", **tombstone, **mark, **more)
        return json.dumps(json.loads(row) | {"value": REDACTED_VALUE})

    scrubbed = moved_off("k6", _M, dest)
    versions = [_version_row("ns1", "k6", _M, 2, s, **mark), scrubbed]
    versions += [_version_row("ns1", k, m, 2, s, **mark) for k, m in (("k7", m7), ("k8", m8))]
    duplicate = {"status": "duplicate", "duplicate_of": dest}
    versions.append(_version_row("ns1", "k9", m9, 2, s, **mark, **duplicate))
    heads = [
        scrubbed,
        moved_off("k7", m7, hop),
        moved_off("k8", m8, gone),
        moved_off("k9", m9, dest, status="duplicate"),
        _version_row(
            "ns1",
            "k7-a",
            hop,
            1,
            s,
            tombstoned_at="2026-01-01 00:00:01",
            duplicate_of=last,
            status="duplicate",
        ),
        _version_row("ns1", "k7-b", last, 1, s),
        _version_row("ns1", "k8-new", gone, 1, s, tombstoned_at="2026-01-01 00:00:01"),
    ]
    moved = _version_row("ns1", "k6-new", dest, 1, s)
    m10, dup, other = (str(uuid.UUID(int=i)) for i in (80, 70, 71))
    versions.append(_version_row("ns1", "k10", m10, 2, s, **mark))
    tenth = moved_off("k10", m10, dup)
    deleted_dup = {"tombstoned_at": "2026-01-01 00:00:01", "status": "duplicate"}
    heads += [
        tenth,
        _version_row("ns1", "k10-a", dup, 1, s, **deleted_dup, duplicate_of=other),
        _version_row("ns1", "k10-x", other, 1, "b" * 64),
    ]
    m11, a11, f11, m12, a12, b12, f12 = (str(uuid.UUID(int=i)) for i in range(81, 88))
    moved_at = "2026-01-01 00:00:01"
    left = [
        _version_row("ns1", "k11", m11, 2, s, **mark),
        moved_off("k11", m11, a11),
        _version_row("ns1", "k11-a", a11, 1, s),
        _version_row("ns1", "k12", m12, 2, s, **mark),
        moved_off("k12", m12, a12),
        _version_row("ns1", "k12-a", a12, 1, s),
        _version_row("ns1", "k12-a", a12, 2, s, tombstoned_at=moved_at, duplicate_of=b12),
        _version_row("ns1", "k12-b", b12, 1, s),
    ]
    fresh = [
        _version_row("ns1", "k11", f11, 4, "b" * 64),
        moved_off("k12", m12, a12),
        _version_row("ns1", "k12-a", f12, 3, "b" * 64),
        _version_row("ns1", "k11-a", a11, 1, s),
        _version_row("ns1", "k12-b", b12, 1, s),
    ]
    refusal = {"org": "o", "namespace": "ns1", "agent": "a", "user_id": "u", "session_id": "-"}
    refusal |= {"scope_kind": "identity", "scope_value": "ns1", "actor": "human:alice"}
    refusal |= {"kind": "value", "units": 0, "digest": "e" * 64}
    tables = ("memory", "memory_versions", "memory_refusals", "audit_log", "blacklist")
    setup = [clickhouse_local.ddl(t) for t in (*tables, "namespace_grants", *_SHARED)]
    setup += [clickhouse_local.ddl(t) for t in ("memory_records", "memory_record_versions")]
    setup.append(clickhouse_local.ddl("memory_change_requests"))
    setup += [_insert("memory_versions", r) for r in (*versions, *heads[1:4], tenth, moved)]
    setup += [_insert("memory_versions", r) for r in left]
    setup += [_insert("memory", r) for r in (*heads, moved, *fresh)]
    setup.append(_insert("memory_refusals", json.dumps(refusal)))

    async def entries() -> list[dict[str, Any]]:
        ch = clickhouse_local.LocalCH(*setup)
        return [e async for e in restore_carry._entries(ch, [], lambda org: True, [])]

    got = asyncio.run(entries())
    deleted = sorted(e["memory_key"] for e in got if e["kind"] == "memory_delete")
    assert deleted == ["k10", "k8", "k9"]
    by = {(e["memory_id"], int(e["version"])): e for e in got if e["kind"] == "redaction"}
    for mid in (_M, m7, m11, m12):
        assert (by[(mid, 2)]["head_keeps"], by[(mid, 2)]["head_value"]) == (1, "")
        assert len(by[(mid, 2)]["head_quotes"]) == len(by[(mid, 2)]["head_terms"]) == 64
        # The tombstone holds a placeholder hash: the live head's value stands for it.
        assert by[(mid, 3)]["head_value"] == restore_carry._value_sha(json.dumps("text a"))
    for mid in (m8, m9, m10):
        assert (by[(mid, 2)]["head_keeps"], by[(mid, 2)]["head_value"]) == (0, "")
        assert by[(mid, 2)]["head_quotes"] == by[(mid, 2)]["head_terms"] == ""


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_a_key_moved_to_a_live_row_is_no_delete_of_a_value_its_identity_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On clickhouse-local, the export's deletes of one identity. A backup holds kA at
    alpha. Then kA was changed to beta and moved to kC with no redirect, kC changed to
    gamma, and kB written with beta and deleted: the delete's point refusal holds beta's
    hash, which the move's tombstone of kA keeps. The writer deleted kB alone: the record
    holds no delete of kA, and the copy keeps alpha. So for kG, a row stored with no hash
    moved to kC, whose value a refusal also holds. kD moved to a row deleted since, and kF
    was a duplicate the writer deleted, whose version below names the same canonical:
    both are deletes. kH moved to kI, which its write found a duplicate of kX, and the
    writer deleted kI: kX serves another value, so kH's move leads to no live head that
    serves what it moved, and is a delete too. kK moved to kL, which moved on to kM, and a
    fresh row took kL since, which the store's heads then hold of it, while kM was
    changed: kL's last row of the moved memory is read from the history, and kK is kept.
    kN moved to kO, which moved on to kP, deleted since, and a fresh row took kO: kN leads
    to no live head and is a delete, and so are kO's move to the deleted kP and kP. kQ
    moved to kR, a namespace restored into itself under agent b holds kR's memory id too,
    b deleted it, kR moved on to kS and a fresh row took kR: the heads hold the id only as
    b's dead end, so kR's last row is read from the history, and kQ is kept. So is kU,
    whose kV b moved on to kW and then deleted: the heads hold the id only as b's move to
    a deleted row. A move keeps its identity: kY moved to kZ, which moved on to kZ2,
    deleted since, and b's kZ, the same memory id, moved on to a live kZb: kY's chain
    under its own identity leads to no live head, and kY, kZ's move and kZ2 are deletes.
    kAA's move merged into the writer's live row in another session, which its tombstone
    names: no row of its own session holds that id, one other does, and kAA is kept. kAC's
    names an id two sessions hold live, which no row tells apart: a delete. kAH merged
    into a row of another session that moved on since, a fresh row taking its key: that
    session's chain is followed, and kAH is kept. kAI merged into a row of another
    session, which agent b's restored copy holds too; that session's own chain ended in a
    delete: two identities hold the id, and kAI is a delete. kAE moved to kAF, a
    duplicate of kAG in another session, which serves its value, and the writer deleted
    kAF: kAE is kept, and kAF is a delete. Those that name a row are read a page a row."""
    from server.core import ch_stream
    from tests.unit import clickhouse_local

    async def stream(ch: Any, sql: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        for row in await ch.query_all(sql, params=params):
            yield row

    monkeypatch.setattr(ch_stream, "stream_rows", stream)
    monkeypatch.setattr(restore_carry, "_NAMED_PAGE", 1)
    alpha, beta, gamma = "a" * 64, "b" * 64, "c" * 64
    m_a, m_c, m_b, m_d, m_e, m_f, m_g = (str(uuid.UUID(int=i)) for i in range(80, 87))
    m_h, m_i, m_x = (str(uuid.UUID(int=i)) for i in range(87, 90))
    m_k, m_l, m_m, m_l2, m_n, m_o, m_p, m_o2 = (str(uuid.UUID(int=i)) for i in range(90, 98))
    m_q, m_r, m_s, m_r2 = (str(uuid.UUID(int=i)) for i in range(98, 102))
    m_u, m_v, m_w, m_x, m_v2 = (str(uuid.UUID(int=i)) for i in range(102, 107))
    m_y, m_z, m_z2, m_z3, m_z4, m_zb = (str(uuid.UUID(int=i)) for i in range(107, 113))
    b = {"agent": "b"}
    m_aa, m_ab, m_ac, m_ad = (str(uuid.UUID(int=i)) for i in range(113, 117))
    m_ah, m_ah1, m_ah2, m_ai, m_ai1, m_ai2 = (str(uuid.UUID(int=i)) for i in range(117, 123))
    m_ae, m_af, m_ag, m_f3, m_f4 = (str(uuid.UUID(int=i)) for i in range(123, 128))
    s5, s6, s7 = ({"session_id": s} for s in ("s5", "s6", "s7"))
    as_dup = {"status": "duplicate", "duplicate_of": m_ag}
    duplicate = {"status": "duplicate", "duplicate_of": m_x}
    gone = {"tombstoned_at": "2026-01-01 00:00:02"}
    unhashed = {"value": json.dumps("text g")}

    def moved(key: str, mid: str, version: int, sha: str, to: str, **more: Any) -> str:
        tombstone = {"tombstoned_at": "2026-01-01 00:00:01", "duplicate_of": to}
        return _version_row("ns1", key, mid, version, sha, **tombstone, **more)

    heads = [
        moved("kA", m_a, 3, beta, m_c),
        _version_row("ns1", "kC", m_c, 2, gamma),
        _version_row("ns1", "kB", m_b, 2, beta, **gone),
        moved("kD", m_d, 2, beta, m_e),
        _version_row("ns1", "kE", m_e, 1, beta, **gone),
        _version_row("ns1", "kF", m_f, 2, beta, **gone, status="duplicate", duplicate_of=m_c),
        moved("kG", m_g, 2, "0", m_c, **unhashed),
        moved("kH", m_h, 2, beta, m_i),
        _version_row("ns1", "kI", m_i, 2, beta, **gone, **duplicate),
        _version_row("ns1", "kX", m_x, 1, gamma),
        moved("kK", m_k, 3, beta, m_l),
        _version_row("ns1", "kL", m_l2, 3, "d" * 64),
        _version_row("ns1", "kM", m_m, 2, gamma),
        moved("kN", m_n, 3, beta, m_o),
        _version_row("ns1", "kO", m_o2, 3, "d" * 64),
        _version_row("ns1", "kP", m_p, 2, beta, **gone),
        moved("kQ", m_q, 3, beta, m_r),
        _version_row("ns1", "kR", m_r, 2, beta, agent="b", **gone),
        _version_row("ns1", "kR", m_r2, 3, "d" * 64),
        _version_row("ns1", "kS", m_s, 2, gamma),
        moved("kU", m_u, 3, beta, m_v),
        moved("kV", m_v, 2, beta, m_w, agent="b"),
        _version_row("ns1", "kW", m_w, 2, beta, agent="b", **gone),
        _version_row("ns1", "kV", m_v2, 3, "d" * 64),
        _version_row("ns1", "kX", m_x, 2, gamma),
        moved("kY", m_y, 3, beta, m_z),
        _version_row("ns1", "kZ", m_z3, 3, "d" * 64),
        _version_row("ns1", "kZ2", m_z2, 2, beta, **gone),
        _version_row("ns1", "kZ", m_z4, 3, "d" * 64, **b),
        _version_row("ns1", "kZb", m_zb, 1, beta, **b),
        moved("kAA", m_aa, 2, beta, m_ab),
        _version_row("ns1", "k9", m_ab, 1, beta, session_id="s2"),
        moved("kAC", m_ac, 2, beta, m_ad),
        *(_version_row("ns1", "k9", m_ad, 1, beta, session_id=s) for s in ("s3", "s4")),
        moved("kAH", m_ah, 2, beta, m_ah1),
        _version_row("ns1", "k11", m_f3, 3, "d" * 64, **s6),
        _version_row("ns1", "k12", m_ah2, 1, beta, **s6),
        moved("kAI", m_ai, 2, beta, m_ai1),
        _version_row("ns1", "k13", m_ai1, 1, beta, **s7, **b),
        _version_row("ns1", "k13", m_f4, 3, "d" * 64, **s7),
        _version_row("ns1", "k14", m_ai2, 2, beta, **s7, **gone),
        moved("kAE", m_ae, 2, beta, m_af),
        _version_row("ns1", "kAF", m_af, 2, beta, **gone, **as_dup),
        _version_row("ns1", "kAG", m_ag, 1, beta, **s5),
    ]
    versions = [
        _version_row("ns1", "kA", m_a, 1, alpha),
        _version_row("ns1", "kA", m_a, 2, beta),
        _version_row("ns1", "kC", m_c, 1, beta),
        _version_row("ns1", "kB", m_b, 1, beta),
        _version_row("ns1", "kD", m_d, 1, beta),
        _version_row("ns1", "kF", m_f, 1, beta, status="duplicate", duplicate_of=m_c),
        _version_row("ns1", "kG", m_g, 1, "0", **unhashed),
        _version_row("ns1", "kH", m_h, 1, beta),
        _version_row("ns1", "kI", m_i, 1, beta, **duplicate),
        *(
            _version_row("ns1", k, m, v, sha)
            for k, m in (("kK", m_k), ("kN", m_n))
            for v, sha in ((1, alpha), (2, beta))
        ),
        _version_row("ns1", "kL", m_l, 1, beta),
        moved("kL", m_l, 2, beta, m_m),
        _version_row("ns1", "kM", m_m, 1, beta),
        _version_row("ns1", "kO", m_o, 1, beta),
        moved("kO", m_o, 2, beta, m_p),
        _version_row("ns1", "kP", m_p, 1, beta),
        *(_version_row("ns1", "kQ", m_q, v, sha) for v, sha in ((1, alpha), (2, beta))),
        _version_row("ns1", "kR", m_r, 1, beta),
        _version_row("ns1", "kR", m_r, 1, beta, agent="b"),
        moved("kR", m_r, 2, beta, m_s),
        _version_row("ns1", "kS", m_s, 1, beta),
        *(_version_row("ns1", "kU", m_u, v, sha) for v, sha in ((1, alpha), (2, beta))),
        _version_row("ns1", "kV", m_v, 1, beta),
        _version_row("ns1", "kV", m_v, 1, beta, agent="b"),
        moved("kV", m_v, 2, beta, m_x),
        _version_row("ns1", "kW", m_w, 1, beta, agent="b"),
        _version_row("ns1", "kX", m_x, 1, beta),
        *(_version_row("ns1", "kY", m_y, v, sha) for v, sha in ((1, alpha), (2, beta))),
        _version_row("ns1", "kZ", m_z, 1, beta),
        moved("kZ", m_z, 2, beta, m_z2),
        _version_row("ns1", "kZ2", m_z2, 1, beta),
        _version_row("ns1", "kZ", m_z, 1, beta, **b),
        moved("kZ", m_z, 2, beta, m_zb, **b),
        *(_version_row("ns1", k, m, 1, beta) for k, m in (("kAA", m_aa), ("kAC", m_ac))),
        *(_version_row("ns1", k, m, 1, alpha) for k, m in (("kAH", m_ah), ("kAI", m_ai))),
        _version_row("ns1", "k11", m_ah1, 1, beta, **s6),
        moved("k11", m_ah1, 2, beta, m_ah2, **s6),
        _version_row("ns1", "k13", m_ai1, 1, beta, **s7),
        moved("k13", m_ai1, 2, beta, m_ai2, **s7),
        _version_row("ns1", "k14", m_ai2, 1, beta, **s7),
        _version_row("ns1", "kAE", m_ae, 1, alpha),
        _version_row("ns1", "kAF", m_af, 1, beta, **as_dup),
        *heads,
    ]
    refusal = {"org": "o", "namespace": "ns1", "agent": "a", "user_id": "u", "session_id": "-"}
    refusal |= {"scope_kind": "identity", "scope_value": "ns1", "actor": "human:alice"}
    refusal |= {"kind": "value", "units": 0}
    digests = (beta, restore_carry._value_sha(json.dumps("text g")))
    tables = ("memory", "memory_versions", "memory_refusals", "audit_log", "blacklist")
    setup = [clickhouse_local.ddl(t) for t in (*tables, "namespace_grants", *_SHARED)]
    setup += [clickhouse_local.ddl(t) for t in ("memory_records", "memory_record_versions")]
    setup += [_insert("memory_versions", r) for r in versions]
    setup += [_insert("memory", r) for r in heads]
    setup += [_insert("memory_refusals", json.dumps(refusal | {"digest": d})) for d in digests]

    async def entries() -> list[dict[str, Any]]:
        ch = clickhouse_local.LocalCH(*setup)
        return [e async for e in restore_carry._entries(ch, [], lambda org: True, [])]

    got = asyncio.run(entries())
    deleted = sorted(e["memory_key"] for e in got if e["kind"] == "memory_delete")
    expected = ["kAC", "kAF", "kAI", "kB", "kD", "kE", "kF", "kH", "kI", "kN", "kO", "kP"]
    expected += ["kY", "kZ", "kZ2"]
    assert deleted == expected
    # The store's audit log holds no call: every one, a move's to a dead end included, is
    # unproven (`_proofs`).
    assert all(e.get("unproven") for e in got if e["kind"] == "memory_delete")


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_redactions_read_leaves_out_only_an_expiry_shell() -> None:
    """On clickhouse-local. An `anonymize` expiry's shell holds the marker value under the
    reason's prefix. `memory.redact` takes a reason with that prefix too, and the version
    it scrubs keeps its hash, that of the marker text when a caller stored it: a
    redaction, carried like any other."""
    from server.memory.domain.expire_reasons import (
        ANONYMIZED_REASON,
        ANONYMIZED_SHA,
        ANONYMIZED_VALUE,
    )
    from server.memory.domain.redaction_lineage import REDACTED_VALUE
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    s, mark = "a" * 64, {"redacted_at": "2026-01-01 00:00:00"}
    shell = {**mark, "value": json.dumps(ANONYMIZED_VALUE)}
    scrubbed = {**mark, "value": REDACTED_VALUE}
    prefixed = f"{ANONYMIZED_REASON} old|human:erin"
    versions = [
        _version_row("ns1", "k", _M, 1, s, **scrubbed, redaction_reason="leak|human:erin"),
        _version_row("ns1", "k", _M, 2, s, **scrubbed, redaction_reason=prefixed),
        _version_row(
            "ns1", "k", _M, 3, ANONYMIZED_SHA, **shell, redaction_reason=ANONYMIZED_REASON
        ),
        _version_row(
            "ns1", "k", _M, 4, ANONYMIZED_SHA, **shell, redaction_reason=f"{ANONYMIZED_REASON}|ttl"
        ),
        # A caller's write of the marker text, scrubbed by a redaction under the prefix.
        _version_row("ns1", "k", _M, 5, ANONYMIZED_SHA, **scrubbed, redaction_reason=prefixed),
    ]
    setup = [clickhouse_local.ddl(t) for t in ("memory", "memory_versions", "audit_log")]
    setup += [_insert("memory_versions", r) for r in versions]
    sql = restore_carry._REDACTIONS.format(
        served=SERVED_VALUE,
        quotes=redaction.QUOTES_DIGEST,
        terms=redaction.TERMS_DIGEST,
        ends=restore_carry._REDACTION_ENDS,
    )
    params = {
        "org": "o",
        "anonymized": ANONYMIZED_REASON,
        "anonymized_sha": ANONYMIZED_SHA,
        "anonymized_value": json.dumps(ANONYMIZED_VALUE),
        "by_max": REDACTED_BY_MAX,
        "reason_max": REASON_MAX,
    }
    got = clickhouse_local.run(setup, sql, params)
    assert sorted(int(r["version"]) for r in got) == [1, 2, 5]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_later_checkpoints_read_leaves_out_an_erasure_the_apply_completed() -> None:
    """On clickhouse-local: e1 and e2 hold a checkpoint of the store's saga after the point,
    e3 one before it. An apply of the record completed e1 since: until a part merge keeps
    the apply's later row alone, e1 is left out by that row."""
    from tests.unit import clickhouse_local

    actor, ids = (
        f"{erasure_ledger.APPLY_ACTOR_PREFIX}x",
        [f"00000000-0000-0000-0000-0000000000e{i}" for i in (1, 2, 3)],
    )

    def ledger(erasure_id: str, at: str, version: int, **cols: Any) -> str:
        row = {"id": erasure_id, "org": "o", "scope_type": "user_id", "scope_value": "u"}
        row |= {"requester": "r", "status": "in_progress", "version": version}
        return json.dumps(row | {"last_checkpoint_at": at, "actor": "human:dave"} | cols)

    rows = [
        ledger(ids[0], "2026-01-01 00:05:00", 2),
        ledger(ids[0], "2026-01-02 00:00:00", 3, actor=actor, status="completed"),
        ledger(ids[1], "2026-01-01 00:05:00", 1),
        ledger(ids[2], "2025-12-31 23:00:00", 1),
    ]
    setup = [clickhouse_local.ddl("erasure_requests"), "SYSTEM STOP MERGES loom.erasure_requests"]
    setup += [_insert("erasure_requests", r) for r in rows]
    params = {"ids": ids, "point": datetime(2026, 1, 1), "actor": actor}
    got = clickhouse_local.run(setup, restore_carry._LATER_CHECKPOINTS, params)
    assert got == [{"erasure_id": ids[1], "at": "2026-01-01 00:05:00"}]


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_an_unhashed_tombstone_is_matched_to_a_refusal_of_its_own_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On clickhouse-local, a page a row: agent a deleted k1, whose row holds no hash, and
    k2 expired. Agent b's k3 expired with the text a deleted: b holds a point refusal of
    another value, and a's refusal is not its identity's. A redaction of a's deleted k5
    replaced the value its refusal's hash names and kept the empty hash, and so did one of
    a's deleted duplicate k7. Agent a's k6 was moved to a live row, and k10 to a row moved
    again to a live one: the store still serves what they moved, and neither is read.
    k9 was moved to a row deleted since, k11 to an id live only in another namespace, and
    k15 to a duplicate deleted since, which holds no hash its canonical's value can match:
    all are read. A move is told by the version below its tombstone, which names no row:
    k12, a duplicate the writer deleted, and k13, a move's redirect a reject kept and the
    writer deleted, keep the live canonical's id below too, are no move, and are read; k14,
    a rejected row that named another moved to a live row, is a move, and is not.
    Agent a's k8 was swept, which the delete read reads whatever its hash. Agent a's k16,
    of k1's text, was withdrawn, which refuses no text: it is not read."""
    from server.memory.domain.delete_marks import WITHDRAW_VERSION_TRACE
    from server.memory.domain.redaction_lineage import REDACTED_VALUE
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit import clickhouse_local

    monkeypatch.setattr(restore_carry, "_UNHASHED_PAGE", 1)

    def version(agent: str, key: str, value: str, sha: str = "0", **more: str) -> str:
        row = {"org": "o", "namespace": "n", "agent": agent, "user_id": "u1", "session_id": "-"}
        row |= {"memory_key": key, "memory_type": "semantic", "memory_id": str(uuid.uuid4())}
        row |= {"version": 3, "value": json.dumps(value), "content_sha256": sha}
        return json.dumps(row | {"tombstoned_at": "2026-01-01 00:00:00"} | more)

    marker = json.loads(REDACTED_VALUE)  # the value a redaction stores
    scrubbed = {"redacted_at": "2026-01-02 00:00:00"}
    moved_to, deleted_to = str(uuid.uuid4()), str(uuid.uuid4())
    moved_on, moved_again, elsewhere = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    duplicated = str(uuid.uuid4())

    def head(key: str, memory_id: str, namespace: str = "n", **more: Any) -> str:
        row = {"org": "o", "namespace": namespace, "agent": "a", "user_id": "u1"}
        row |= {"session_id": "-", "memory_key": key, "memory_type": "semantic"}
        row |= {"memory_id": memory_id}
        return json.dumps(row | {"version": 1, "value": json.dumps("moved")} | more)

    rows = [
        version("a", "k1", "deleted"),
        version("a", "k2", "expired"),
        version("b", "k3", "deleted"),
        version("a", "k4", "deleted", sha="d" * 64),
        version("a", "k5", marker, "", **scrubbed),
        version("a", "k6", marker, "", **scrubbed, duplicate_of=moved_to),
        version("a", "k9", marker, "", **scrubbed, duplicate_of=deleted_to),
        version("a", "k10", marker, "", **scrubbed, duplicate_of=moved_on),
        version("a", "k11", marker, "", **scrubbed, duplicate_of=elsewhere),
        version("a", "k12", marker, "", **scrubbed, duplicate_of=moved_to, status="duplicate"),
        version("a", "k13", marker, "", **scrubbed, duplicate_of=moved_to, status="rejected"),
        version("a", "k14", marker, "", **scrubbed, duplicate_of=moved_to, status="rejected"),
        version("a", "k7", marker, "", **scrubbed, duplicate_of="d", status="duplicate"),
        version("a", "k8", marker, "", **scrubbed, expire_reason="blacklist.sweep:pid-1"),
        version("a", "k15", marker, "", **scrubbed, duplicate_of=duplicated),
        version("a", "k16", "deleted", source_trace=f"{WITHDRAW_VERSION_TRACE}3"),
    ]

    def below(key: str, **more: str) -> str:
        row = json.loads(version("a", key, "below", "", **more))
        return json.dumps({k: v for k, v in row.items() if k != "tombstoned_at"} | {"version": 2})

    rows += [below(k) for k in ("k6", "k9", "k10", "k11", "k15")]
    # k10's row moved on: its move's tombstone is a version over the row it wrote.
    rows.append(head("k10-a", moved_on))
    rows.append(below("k12", duplicate_of=moved_to, status="duplicate"))
    rows.append(below("k13", duplicate_of=moved_to, status="rejected"))
    rows.append(below("k14", duplicate_of=deleted_to, status="rejected"))
    setup = [clickhouse_local.ddl(t) for t in ("memory_versions", "memory_refusals", "memory")]
    setup += [_insert("memory_versions", r) for r in rows]
    setup += [
        _insert("memory", head("k6-new", moved_to)),
        _insert("memory", head("k9-new", deleted_to, tombstoned_at="2026-01-03 00:00:00")),
        _insert(
            "memory",
            head(
                "k10-a",
                moved_on,
                version=2,
                tombstoned_at="2026-01-03 00:00:00",
                duplicate_of=moved_again,
            ),
        ),
        _insert("memory", head("k10-b", moved_again)),
        _insert("memory", head("k11-new", elsewhere, namespace="other")),
        _insert(
            "memory",
            head(
                "k15-dup",
                duplicated,
                tombstoned_at="2026-01-03 00:00:00",
                duplicate_of=moved_to,
                status="duplicate",
            ),
        ),
    ]
    served = clickhouse_local.run(
        setup, f"SELECT {SERVED_VALUE} AS s FROM loom.memory_versions WHERE memory_key = 'k1'"
    )[0]["s"]

    def refusal(agent: str, digest: str) -> str:
        row = {"org": "o", "namespace": "n", "agent": agent, "user_id": "u1", "session_id": "-"}
        row |= {"scope_kind": "identity", "scope_value": "n", "actor": "human:alice"}
        return json.dumps(row | {"kind": "value", "units": 0, "digest": digest})

    setup += [
        _insert("memory_refusals", refusal("a", restore_carry._value_sha(served))),
        _insert("memory_refusals", refusal("b", "e" * 64)),
    ]

    async def read() -> list[dict[str, Any]]:
        return [r async for r in restore_carry._unhashed(clickhouse_local.LocalCH(*setup), "o")]

    read_back = [(r["agent"], r["memory_key"]) for r in asyncio.run(read())]
    assert read_back == [
        ("a", "k1"),
        ("a", "k11"),
        ("a", "k12"),
        ("a", "k13"),
        ("a", "k15"),
        ("a", "k5"),
        ("a", "k7"),
        ("a", "k9"),
    ]


def test_a_refusal_of_another_identity_of_the_value_does_not_stand_for_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Agents a and b of one user deleted one text: the copy holds a's refusal row, and
    b's is written, as an export of the copy then reads b's tombstone as a delete only
    through a refusal of b's own identity (`_DELETES`)."""
    copy = _Copy(monkeypatch, _copy())
    digest = "a" * 64
    copy.held = {("identity", "n", "a", "u1", "-", "value", "0", digest)}
    value = {"fingerprints": [["value", 0, digest]]}
    path = _record(tmp_path, _refusal(AFTER) | value, _refusal(AFTER) | value | {"agent": "b"})
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((name, rows),) = copy.issued
    assert name == "refusals" and [r["agent"] for r in rows] == ["b"]
    assert "skipped: the copy holds it" in capsys.readouterr().out


def test_the_fingerprint_and_unhashed_reads_bind_lists_in_parts_one_form_field_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch's fingerprints, and a page's unhashed tombstones, go in parts that fit one
    form field, every key asked for once."""
    from server.core.ch_params import fits

    parts: list[list[Any]] = []

    def asked(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        parts.append(params["keys"])
        return []

    ch = RecordingCH().on("FROM loom.memory_refusals WHERE org", asked)
    run = restore_carry._Apply(ch, False, POINT, "x", "t", NOW, POINT, POINT)
    entries = [
        _refusal(AFTER) | {"scope_value": f"namespace-{i:05d}-" + "n" * 40} for i in range(500)
    ]
    asyncio.run(restore_carry._held_fingerprints(run, entries))
    assert len(parts) > 1 and all(fits(part) for part in parts)
    assert sum(len(part) for part in parts) == 2 * len(entries)

    parts.clear()
    stored = [
        {
            "namespace": f"namespace-{i:05d}-" + "n" * 40,
            "agent": "a" * 20,
            "user_id": "u" * 40,
            "session_id": str(uuid.UUID(int=i)),
            "memory_key": "k",
            "memory_id": str(uuid.UUID(int=i)),
            "version": 1,
            "swept": "",
            "tombstoned_at": "2026-01-01 00:00:00",
            "served": '"text"',
            "scrubbed": False,
            "hidden": False,
            "moved_to": "",
        }
        for i in range(restore_carry._UNHASHED_PAGE - 1)
    ]
    page = RecordingCH().on("content_sha256 IN ('', '0')", [dict(r) for r in stored])

    async def read() -> list[Any]:
        return [r async for r in restore_carry._unhashed(page.on("toString(digest)", asked), "o")]

    assert asyncio.run(read()) == []
    assert len(parts) > 1 and all(fits(part) for part in parts)
    assert sum(len(part) for part in parts) == len(stored)


@pytest.mark.skipif(
    __import__("tests.unit.clickhouse_local", fromlist=["CLICKHOUSE"]).CLICKHOUSE is None,
    reason="clickhouse binary not installed",
)
def test_the_held_fingerprints_read_names_the_identity_that_recorded_each() -> None:
    """On clickhouse-local: the copy holds agent a's refusal of a value, which b's of the
    same value is not."""
    from tests.unit import clickhouse_local

    digest = "a" * 64
    row = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u1", "session_id": "-"}
    row |= {"scope_kind": "identity", "scope_value": "n", "actor": "human:alice"}
    row |= {"kind": "value", "units": 0, "digest": digest}
    setup = [clickhouse_local.ddl("memory_refusals"), _insert("memory_refusals", json.dumps(row))]
    keys = [("identity", "n", agent, "u1", "-", "value", 0, digest) for agent in ("a", "b")]
    got = clickhouse_local.run(setup, restore_carry._HELD_FINGERPRINTS, {"org": "o", "keys": keys})
    assert [restore_carry._fingerprint_key(r) for r in got] == [
        ("identity", "n", "a", "u1", "-", "value", "0", digest)
    ]


@pytest.mark.parametrize(
    ("mark", "actor", "want"),
    [
        ("leak|team|alice", "team|alice", ("leak", "team|alice")),
        ("a|b|team|alice", "team|alice", ("a|b", "team|alice")),
        ("leak|", "", ("leak", "")),
        ("leak|alice", None, ("leak", "alice")),
        # The mark of an actor no row names: the actor is not guessed.
        ("leak|team|alice", None, ("leak|team|alice", "")),
        ("leak|bob", "alice", ("leak", "bob")),
        ("leak|" + "x" * 128, "x" * 200, ("leak", "x" * 200)),
    ],
)
def test_a_redaction_s_actor_is_the_one_its_row_names(
    mark: str, actor: str | None, want: tuple[str, str]
) -> None:
    """The mark's `reason|actor` is split by the actor the store's `memory.redact` row
    names, the separator in either part; without one, at its only separator."""
    e = {"redaction_reason": mark} | ({} if actor is None else {"redacted_by": actor})
    assert restore_carry._attribution(e) == want


def test_a_profile_s_mark_two_calls_share_names_no_actor(tmp_path: Path) -> None:
    """Two calls in one second whose reason and actor join to one text mark versions of the
    namespace alike: a profile version one of them marked beside its own names neither."""
    mark = "late|team|bob"
    calls = [_redaction(AFTER) | {"redaction_reason": mark, "redacted_by": "bob"}]
    calls.append(calls[0] | {"memory_id": str(uuid.uuid4()), "redacted_by": "team|bob"})
    profile = {k: v for k, v in calls[0].items() if k != "redacted_by"}

    def actor(*entries: dict[str, Any]) -> tuple[str, str]:
        carries = restore_carry._key_carries(_record(tmp_path, *entries))
        return restore_carry._attribution(profile, carries["actors"])

    assert actor(calls[0]) == ("late|team", "bob")
    assert actor(calls[1]) == ("late", "team|bob")
    assert actor(*calls) == actor(*reversed(calls)) == (mark, "")


def test_a_floor_keeps_a_proven_memory_delete_s_reach_over_the_chunks() -> None:
    """An entry the record does not prove, a memory.delete at t0, beside the proven
    memory.delete at T1 and memory.delete_version of v30 at T2: both take every chunk of the
    key by their memory.delete's time, so the floor reaches as far as the earlier, and the
    proven carry covers the entry."""
    from server.memory.domain.delete_marks import ChunkRule

    t1 = AFTER.replace(tzinfo=None, microsecond=0)
    t0, t2 = t1 - timedelta(seconds=5), t1 + timedelta(seconds=30)
    key = ("o", "n", "a", "u", "-", "k")
    run = SimpleNamespace(
        newest={key: (40, 30)},
        deleted={key: (t2, {"semantic": Removed(40, t2)})},
        swept={},
        chunk_rules={key: ChunkRule(30, t1)},
    )
    own = restore_carry._Bound(15, False, t0, {"semantic": Removed(15, t0)}, False, t0)
    floor = restore_carry._floor(run, key, own)  # type: ignore[arg-type]
    assert floor is not None and (floor.checked, floor.whole_by) == (True, t0)
    assert restore_carry._covers(run, key, own) is True  # type: ignore[arg-type]
    # A memory.delete after the proven one's reaches past it: the carry does not cover it.
    late = own._replace(before=t2, whole_by=t2, types={"semantic": Removed(15, t2)})
    assert restore_carry._covers(run, key, late) is False  # type: ignore[arg-type]


def test_a_later_head_s_bound_of_an_applied_copy_s_tombstone_takes_its_chunk_rule() -> None:
    """An apply's tombstone whose newest delete was a clear, under a later live head of the
    copy: its bound retires the chunks as the memory.delete_version its trace names did,
    keeping every live head's."""
    from server.memory.domain.delete_marks import ChunkRule

    key = ("o", "n", "a", "u", "-", "k")
    e = dict(
        zip(("org", "namespace", "agent", "user_id", "session_id", "memory_key"), key, strict=True)
    )
    e |= {"version": 50, "checked": None, "memory_type": "semantic", "at": _iso(AFTER)}
    e |= {"removed_types": [["semantic", 30, _iso(AFTER)]], "chunks": [30, None]}
    at = AFTER.replace(tzinfo=None, microsecond=0)
    run = SimpleNamespace(
        newest={key: (50, None)},
        deleted={key: (at, {"semantic": Removed(30, at)})},
        chunk_rules={key: ChunkRule(30, None)},
        apart=set(),
    )
    bound = restore_carry._bound(run, e, SimpleNamespace(tombstoned_at=None, version=60))  # type: ignore[arg-type]
    assert bound is not None and (bound.checked, bound.whole_by) == (True, None)


def test_the_kept_change_request_rows_are_cut_to_fit_the_form_fields() -> None:
    """The rows the store holds on the purged keys may outgrow one form field: they are
    bound as several parameters, each within it, and only those of the keys it covers,
    each kept when asked past the time the kept asks name."""
    from server.core.ch_params import FIELD_BYTES, fits
    from server.memory.store import change_requests

    kept = [(str(uuid.UUID(int=i)), f"{i:064x}", f"agent-{i}", f"{i:064x}") for i in range(1000)]
    assert not fits(kept)
    keys = [("a", "u", "-", "k")]
    other = {("b", "u", "-", "k"): [("x", "y", "z", "t")]}
    asks = change_requests.KeptAsks({keys[0]: kept, **other}, NOW.replace(tzinfo=None))
    where, params = change_requests._keys_where("o", "n", keys, datetime(2026, 1, 1), asks)
    parts = [v for name, v in params.items() if name.startswith("kept") and name != "kept_after"]
    assert len(parts) > 1 and "{kept_1:Array(Tuple(String, String, String, String))}" in where
    assert all(fits(p, limit=FIELD_BYTES) for p in parts)
    assert sorted(r for p in parts for r in p) == sorted(kept)
    assert "asked_at <= {kept_after:DateTime64(3)}" in where


def _counted_chunks(monkeypatch: pytest.MonkeyPatch, made: list[datetime]) -> None:
    """The copy holds chunks made at `made`, none a live head writes: a count of those a
    bound takes is the number made by its time."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    async def retire(key: Any, *, before: datetime, apply: bool, **_: Any) -> int:
        assert not apply
        return sum(at <= before for at in made)

    async def none_live(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(handlers, "retire_unheaded_chunks", retire)
    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(memory_repo, "live_rows_for_keys", none_live)


def test_a_dry_run_counts_a_chunk_both_parts_of_a_bound_take_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory.delete at T1 and a memory.delete_version at T3 take every chunk made by T1
    and those no live head writes by T3: of chunks made at T0 and T2, the dry run counts
    two, not the earlier one twice. An unproven delete at T4 then counts the chunk made at
    T35 as the one only it takes, as `_unproven_rows` subtracts the floor's count."""
    from server.memory.app import handlers
    from server.memory.domain.delete_marks import ChunkRule

    t0 = AFTER.replace(tzinfo=None, microsecond=0)
    t1, t2, t3, t35, t4 = (t0 + timedelta(seconds=s) for s in (10, 20, 30, 35, 40))
    _counted_chunks(monkeypatch, [t0, t2, t35])
    key = ("o", "n", "a", "u", "-", "k")

    async def counted(before: datetime, checked: bool, whole_by: datetime | None) -> int:
        return await handlers.retire_headless(
            key,
            {},
            version=5,
            before=before,
            checked=checked,
            apply=False,
            summaries=False,
            whole_by=whole_by,
        )

    assert asyncio.run(counted(t3, True, t1)) == 2
    run = SimpleNamespace(
        newest={key: (31, 30)},
        deleted={key: (t3, {"semantic": Removed(31, t3)})},
        swept={},
        chunk_rules={key: ChunkRule(30, t1)},
    )
    own = restore_carry._Bound(41, False, t4, {"semantic": Removed(41, t4)}, False, t4)
    floor = restore_carry._floor(run, key, own)  # type: ignore[arg-type]
    assert floor is not None and (floor.checked, floor.before, floor.whole_by) == (True, t3, t1)
    unproven = asyncio.run(counted(t4, False, t4))
    assert unproven - asyncio.run(counted(floor.before, floor.checked, floor.whole_by)) == 1

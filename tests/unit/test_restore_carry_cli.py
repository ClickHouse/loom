"""`loom restore-carry`: the export writes the record a restore would lose, owner-only and
without memory values; the apply issues again in the restored copy each entry from the
point on, after reading what the copy holds, and refuses what it cannot run."""

from __future__ import annotations

import asyncio
import json
import stat
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import app, restore_carry
from server.cli._apply import APPLY_HINT
from server.memory.domain.provenance import cli_actor, pipeline_actor
from tests.unit.ch_fake import RecordingCH

DEPLOYMENT = "d-1"
SECRET = "the vault code is 4417"
NOW = datetime.now(UTC).replace(microsecond=0)
POINT = NOW - timedelta(hours=2)
BEFORE = POINT - timedelta(minutes=5)
AFTER = POINT + timedelta(minutes=5)


def _iso(at: datetime) -> str:
    return at.isoformat()


def _authority(ch: RecordingCH, deployment: str = DEPLOYMENT) -> RecordingCH:
    row = {"authority": "clickhouse", "epoch": 1, "deployment_id": deployment}
    return ch.on("FROM loom.storage_authority", [row]).on("FROM loom.worker_status", [{"n": 0}])


@pytest.fixture(autouse=True)
def _clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg
    from server.settings import settings

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")


# --------------------------------------------------------------------------- export


def _store(*, patterns: bool = True) -> RecordingCH:
    """A current store holding one removal of each kind and no running erasure; with
    `patterns` false, its blacklist read fails."""
    ch = _authority(RecordingCH())
    ch.on(
        "FROM loom.erasure_requests FINAL WHERE requested_at",
        [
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
            },
        ],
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
    ch.on("content_sha256 IN ('', '0')", [])
    redacted = {
        "namespace": "n",
        "memory_id": "m-0",
        "version": 2,
        "redaction_reason": "leak|human:erin",
        "redacted_at": "2000-01-01T00:00:00Z",
        "sha": "c" * 64,
        "head_sha": "c" * 64,
        "head_served": '"the head"',
    }
    ch.on("redacted_at IS NOT NULL", [redacted])
    # The store's `memory.redact` call of m-0 ended after it marked the version.
    ends = [datetime(1999, 1, 1), datetime(2000, 1, 1, 0, 0, 3)]
    ch.on("FROM loom.audit_log", [{"mid": "m-0", "ends": ends}])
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
            }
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
        "FROM loom.namespace_grants FINAL WHERE revoked_at",
        [
            {
                "org": "o",
                "namespace": "n",
                "subject": "carol",
                "revoked_at": "2000-01-01T00:00:00Z",
            }
        ],
    )
    return ch


def test_the_export_writes_every_kind_owner_only_without_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "carry.jsonl"
    ch = _store()
    assert asyncio.run(restore_carry.export(ch, out)) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    header, *entries = (json.loads(line) for line in out.read_text().splitlines())
    assert header["format"] == "loom-restore-carry" and header["version"] == 1
    assert header["deployment_id"] == DEPLOYMENT
    exported = datetime.fromisoformat(header["exported_at"])
    assert exported - datetime.fromisoformat(header["erasures_from"]) == timedelta(days=89)
    *entries, end = entries
    assert end == {"kind": "end", "entries": 6}
    assert [e["kind"] for e in entries] == [
        "refusal",
        "memory_delete",
        "redaction",
        "blacklist",
        "erasure",
        "grant_revoke",
    ]
    assert all(e["at"] == "2000-01-01T00:00:00+00:00" for e in entries)
    refusal, delete, redaction, pattern, erasure, revoke = entries
    assert redaction["memory_id"] == "m-0" and redaction["redaction_reason"] == "leak|human:erin"
    # The store's head serves the version's text, by its real hash.
    assert (redaction["head_keeps"], redaction["head_value"]) == (1, "")
    assert redaction["ended_at"] == "2000-01-01T00:00:03+00:00"
    assert "head_sha" not in redaction and "head_served" not in redaction
    # An expiry's anonymized row is no redaction.
    (redactions,) = ch.statements("redacted_at IS NOT NULL")
    assert redactions.params["anonymized"] == "expired:anonymize"
    assert refusal["org"] == "o" and refusal["actor"] == "human:alice"
    assert refusal["fingerprints"] == [["literal", 5, "b" * 64], ["value", 0, "a" * 64]]
    assert delete["memory_key"] == "k1" and delete["version"] == 7
    # A blacklist sweep's tombstones, which record no refusal, are read too.
    (deletes,) = ch.statements("expire_reason, '') AS swept")
    assert deletes.params["sweep"] == "blacklist.sweep:"
    assert pattern["pattern_id"] == "p-1" and pattern["created_by"] == "human:bob"
    assert erasure["id"] == "e-1" and erasure["purge"] is True
    assert erasure["requested_at"] == "1999-12-31T23:59:00+00:00"
    assert set(erasure) == {"kind", "at", "id", "org", "scope_type", "scope_value"} | {
        "purge",
        "requester",
        "urgency",
        "mirror_marked",
        "requested_at",
    }
    assert revoke["subject"] == "carol"
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.strip().endswith(
        "erasure 1, memory_delete 1, redaction 1, refusal 1, blacklist 1, grant_revoke 1"
    )


@pytest.mark.parametrize("status", ["queued", "in_progress", "failed"])
def test_the_export_refuses_an_erasure_that_has_not_completed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """Its refusals may be recorded and its deletes not, and a copy from before its
    request holds no ledger row to finish it from: an abandoned one too (`failed` past
    the recovery worker's attempts)."""
    running = _authority(RecordingCH())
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
    point = ["--point", _iso(POINT)]
    assert app.main(["restore-carry", "apply", "--file", str(tmp_path / "x"), *point]) == 2
    assert capsys.readouterr().err.count("loom reconcile") == 2
    assert not (tmp_path / "x").exists()


# --------------------------------------------------------------------------- apply


def _record(tmp_path: Path, *entries: dict[str, Any], deployment: str = DEPLOYMENT) -> Path:
    path = tmp_path / "carry.jsonl"
    header = {
        "format": "loom-restore-carry",
        "version": 1,
        "deployment_id": deployment,
        "exported_at": _iso(NOW),
        "erasures_from": _iso(NOW - timedelta(days=89)),
    }
    end = {"kind": "end", "entries": len(entries)}
    path.write_text("".join(json.dumps(line) + "\n" for line in (header, *entries, end)))
    return path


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
    }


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
    }


def _redaction(at: datetime) -> dict[str, Any]:
    return {
        "kind": "redaction",
        "at": _iso(at),
        "org": "o",
        "namespace": "n",
        "memory_id": "00000000-0000-0000-0000-0000000000a1",
        "version": 4,
        "redaction_reason": "leak|human:erin",
        "sha": "c" * 64,
        "head_keeps": 0,
        "head_value": "",
        "ended_at": "",
    }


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
        from server.code.app.index import repo_registry
        from server.erasure.app import saga
        from server.identity.app import grants
        from server.knowledge.store import connected_accounts
        from server.memory.app import blacklist, curation, handlers
        from server.memory.app.provenance import writer_actor
        from server.memory.store import refusals
        from server.observability import audit

        self.ch = ch
        self.issued: list[tuple[str, Any]] = []
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.heads: dict[str, Any] = {}
        self.held: set[tuple[str, ...]] = set()
        self.fail: set[str] = set()
        self.open: list[dict[str, Any]] = []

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
            return {k: self.heads[k[5]] for k in keys if self.heads.get(k[5]) is not None}

        async def held_refusals(ch: Any, org: str, keys: list[tuple[str, ...]]) -> set[Any]:
            return {k for k in keys if k in self.held}

        async def no_worker_ran(ch: Any = None) -> int:
            return 0

        def unfinished(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"erasure_id": r["id"], "status": "in_progress", **r} for r in self.open]

        async def find_history_target(org: str, memory_id: str, version: int, **_: Any) -> Any:
            return SimpleNamespace(memory_id=memory_id, namespace="n", redacted_at=None)

        async def read_registry(ch: Any = None) -> bool:
            return True

        async def emit(op: str, **kwargs: Any) -> str:
            self.audits.append((op, kwargs))
            return ""

        def blacklist_add(input_obj: Any, pattern_id: str) -> None:
            # The author the row is stamped with.
            self.issued.append(("blacklist.author", writer_actor(fallback=input_obj.created_by)))

        erased = SimpleNamespace(status="completed", residue_count=0, failure_reason="")
        monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
        tombstoned = SimpleNamespace(version=99)
        monkeypatch.setattr(handlers, "tombstone_head", issuer("memory.delete", tombstoned))
        monkeypatch.setattr(refusals, "held_refusals", held_refusals)
        monkeypatch.setattr(refusals, "insert_clickhouse", issuer("refusals", at=1))
        monkeypatch.setattr(blacklist, "add", issuer("blacklist.add", blacklist_add))
        monkeypatch.setattr(saga, "run_saga", issuer("erasure", erased))
        monkeypatch.setattr(memory_repo, "find_history_target", find_history_target)
        scrubbed = SimpleNamespace(redacted=True, refused_head=False)
        monkeypatch.setattr(curation, "redact_version", issuer("redaction", scrubbed))
        monkeypatch.setattr(grants, "revoke_grant", issuer("grants.revoke", lambda i: _revoked()))
        monkeypatch.setattr(connected_accounts, "restore_workers_recent", no_worker_ran)
        ch.on("status != 'completed'", unfinished)
        monkeypatch.setattr(repo_registry, "read_registry", read_registry)
        monkeypatch.setattr(audit, "emit", emit)
        monkeypatch.setattr(audit, "emit_strict", emit)

    def names(self) -> list[str]:
        return [name for name, _ in self.issued if name != "blacklist.author"]


def _revoked() -> Any:
    return SimpleNamespace(revoked=True)


def _versions(redacted_at: datetime | None) -> Any:
    """The copy's rows of the versions a read asks for, each with `redacted_at`."""
    return lambda sql, params: [
        {"mid": m, "version": v, "redacted_at": redacted_at} for m, v in params["pairs"]
    ]


def _grants(granted_at: datetime, revoked_at: datetime | None = None) -> Any:
    """The copy's grant heads of the (org, namespace, subject) a read asks for."""
    return lambda sql, params: [
        {"org": o, "namespace": n, "subject": s, "granted_at": granted_at, "revoked_at": revoked_at}
        for o, n, s in params["keys"]
    ]


def _copy(ch: RecordingCH | None = None) -> RecordingCH:
    """A restored copy of the same deployment that holds none of the record's entries."""
    ch = _authority(ch or RecordingCH())
    ch.on("FROM loom.blacklist WHERE pattern_id", [])
    ch.on("FROM loom.erasure_requests WHERE id = {id:UUID}", [])
    ch.on("max(last_checkpoint_at)", [])
    ch.on("FROM loom.audit_log", [])
    ch.on("FROM loom.memory FINAL", [])
    ch.on("AND (memory_id, version) IN", _versions(None))
    ch.on(
        "FROM loom.namespace_grants FINAL",
        _grants((BEFORE - timedelta(days=1)).replace(tzinfo=None)),
    )
    return ch


def _head(version: int, *, tombstoned: bool = False, lock_mode: str = "") -> Any:
    return SimpleNamespace(
        version=version,
        tombstoned_at=NOW if tombstoned else None,
        lock_mode=lock_mode,
        lock_until=None,
    )


def _run(path: Path, *, apply: bool, ch: RecordingCH, point: datetime = POINT) -> int:
    return asyncio.run(restore_carry.apply_record(path, point, apply=apply, ch=ch))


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
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND status = 'completed'", held)))
    copy.heads = {"k0": _head(12), "k2": _head(1)}
    copy.held = {
        ("identity", "n", "u1", k, str(u), d) for k, u, d in _refusal(BEFORE)["fingerprints"]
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
    """An erasure stamps its completion before its ledger row lands: one stamped within
    the bound before the point is checked against the copy, an earlier one is in it."""
    first, second = "00000000-0000-0000-0000-0000000000e1", "00000000-0000-0000-0000-0000000000e2"
    completed = RecordingCH().on("AND status = 'completed'", [{"erasure_id": second}])
    copy = _Copy(monkeypatch, _copy(completed))
    bound = restore_carry.margin()
    assert bound == timedelta(seconds=2 * 60)  # the default write limit
    late, early = POINT - bound + timedelta(seconds=1), POINT - bound - timedelta(seconds=1)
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
    rc = app.main(["restore-carry", "apply", "--file", str(path), "--point", _iso(POINT)])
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
    else:
        assert copy.issued == []


def test_held_rows_are_skipped_and_a_partly_held_refusal_writes_the_rest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = RecordingCH()
    ch.on("FROM loom.blacklist WHERE pattern_id", [{"pid": _pattern(AFTER)["pattern_id"]}])
    ch.on("FROM loom.erasure_requests WHERE id = {id:UUID}", [_ledger("completed", [])])
    ch.on("FROM loom.namespace_grants FINAL", _grants(NOW, NOW))
    copy = _Copy(monkeypatch, _copy(ch))
    copy.held = {("identity", "n", "u1", "value", "0", "a" * 64)}
    path = _record(tmp_path, _refusal(AFTER), _pattern(AFTER), _erasure(AFTER), _revoke(AFTER))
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
        "scope_type": "user_id",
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
    row = kwargs["row"]
    # Its rows name the record: a later apply of another record trusts them by time alone.
    assert row["attempts"] == 1 and row["actor"] == f"process:cli:restore-carry/{_iso(NOW)}"
    assert row["requested_at"] == requested and row["purge"] is True
    assert f"{entry['id']} (o user_id) at {_iso(AFTER)}: issued, residue 0" in (
        capsys.readouterr().out
    )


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
        _copy(RecordingCH().on("FROM loom.erasure_requests WHERE id = {id:UUID}", [ledger])),
    )
    path = _record(tmp_path, _erasure(AFTER))
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert "would issue (1 steps done in the copy)" in capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    ((_, kwargs),) = copy.issued
    assert kwargs["previously_completed"] == {"memory.tombstone"} | restore_carry._not_restored()
    (read, *_) = copy.ch.statements("FROM loom.erasure_requests WHERE id = {id:UUID}")
    assert "last_checkpoint_at < {before:DateTime}" in read.sql
    assert read.params["before"] == POINT
    assert read.params["actor"] == f"process:cli:restore-carry/{_iso(NOW)}"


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
        (DEPLOYMENT, POINT, "unread", "the workers' last passes could not be read"),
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
    from server.knowledge.store import connected_accounts

    copy = _Copy(monkeypatch, _copy())

    async def workers_recent(ch: Any = None) -> int:
        if offline == "unread":
            raise RuntimeError("worker_status unread")
        return 1 if offline else 0

    monkeypatch.setattr(connected_accounts, "restore_workers_recent", workers_recent)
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
    assert app.main(args) == 2
    assert "is not an ISO 8601 time" in capsys.readouterr().err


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
    out.write_text("\n".join([json.dumps(held), *entries]) + "\n")
    grant = _grants(datetime(1999, 1, 1))
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.namespace_grants FINAL", grant)))
    copy.heads = {"k1": _head(1)}
    assert asyncio.run(restore_carry.apply_record(out, point, apply=True, ch=copy.ch)) == 0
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
    delete's refusal holds the hash of the value. The tombstones are read a page at a
    time, after the last key of the page before, each page's refusals in one read."""
    from server.core.hashing import sha256_value
    from server.memory.store import refusals

    def tombstone(key: str, value: str) -> dict[str, Any]:
        return {
            "namespace": "n",
            "agent": "a",
            "user_id": "u1",
            "session_id": "-",
            "memory_key": key,
            "memory_id": uuid.UUID(int=int(key[1:])),
            "version": 3,
            "swept": "",
            "tombstoned_at": datetime(2000, 1, 1),
            "served": json.dumps(value),
        }

    stored = [tombstone("k1", "deleted"), tombstone("k2", "expired"), tombstone("k3", "deleted")]
    keys = ("namespace", "agent", "user_id", "session_id", "memory_key", "version")

    def page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        after = tuple(params["after"])
        return [r for r in stored if tuple(r[c] for c in keys) > after][: params["page"]]

    asked: list[list[tuple[str, ...]]] = []

    async def held(ch: Any, org: str, keys: list[tuple[str, ...]]) -> set[tuple[str, ...]]:
        asked.append(keys)
        return {k for k in keys if k[5] == sha256_value("deleted")}

    monkeypatch.setattr(refusals, "held_refusals", held)
    monkeypatch.setattr(restore_carry, "_UNHASHED_PAGE", 2)
    ch = _authority(RecordingCH())
    ch.on("FROM loom.erasure_requests", [])
    ch.on("SELECT DISTINCT org FROM (", [{"org": "o"}])
    ch.on("AS fingerprints", [])
    ch.on("content_sha256 IN ('', '0')", page)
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
    ]
    assert "served" not in entries[0] and entries[0]["at"] == "2000-01-01T00:00:00+00:00"
    assert entries[0]["memory_id"] == str(uuid.UUID(int=1))
    assert [len(part) for part in asked] == [2, 1]
    assert asked[0][0] == ("identity", "n", "u1", "value", "0", sha256_value("deleted"))
    (_, second) = ch.statements("content_sha256 IN ('', '0')")
    assert second.params["after"] == ("n", "a", "u1", "-", "k2", 3)
    # The org list reads the tombstones' table too: a sweep records no refusal.
    (orgs,) = ch.statements("SELECT DISTINCT org FROM (")
    assert "FROM loom.memory_versions" in orgs.sql and "FROM loom.memory_refusals" in orgs.sql


def test_a_carried_sweep_tombstone_keeps_the_sweeps_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.memory.app import handlers

    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    calls: list[dict[str, Any]] = []

    async def tombstone_head(head: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(version=11)

    monkeypatch.setattr(handlers, "tombstone_head", tombstone_head)
    copy.heads["k2"] = _head(1)
    swept = [_delete(AFTER, k) | {"swept": "blacklist.sweep:p-1"} for k in ("k1", "k2")]
    assert _run(_record(tmp_path, *swept), apply=True, ch=copy.ch) == 0
    assert calls == [{"refuse_value": False, "expire_reason": "blacklist.sweep:p-1"}] * 2
    # The audit row of the op the tombstones came from, once: the sweep, naming its pattern.
    ((op, audit),) = copy.audits
    assert op == "blacklist.sweep" and audit["subject"]["pattern_id"] == "p-1"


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
    assert _run(_record(tmp_path, carried), apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert "the copy holds erasure e-open (o namespace, in_progress), which the record" in out
    assert f"erasure {carried['id']} (o user_id, in_progress)" not in out


@pytest.mark.parametrize(
    ("held", "head", "target", "unscrubbed", "keeps", "status"),
    [
        ([], False, True, True, 0, "skipped: the copy does not hold the version"),
        ([{"redacted_at": NOW}], False, True, True, 0, "skipped: redacted in the copy"),
        (
            [{"redacted_at": None}],
            False,
            False,
            True,
            0,
            "skipped: the copy does not hold the version",
        ),
        # A redaction an earlier entry ran scrubbed this version as one of its copies.
        ([{"redacted_at": None}], False, True, False, 0, "skipped: redacted in the copy"),
        ([{"redacted_at": None}], False, True, True, 0, "issued"),
        ([{"redacted_at": None}], True, True, True, 0, "issued"),
        # The store's head serves the version's text: the copy's head keeps it, and the
        # copy's history does not.
        (
            [{"redacted_at": None}],
            True,
            True,
            True,
            1,
            "skipped: the copy's head, whose text the store's head still serves",
        ),
        ([{"redacted_at": None}], False, True, True, 1, "issued"),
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
        rows = [{"mid": m, "version": v, "served": '"text"'} for m, v in params["pairs"]]
        return rows if head else []

    def ended(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # A redacted version an apply's redaction ended: its audit row says so.
        mid, last = _redaction(AFTER)["memory_id"], NOW + timedelta(minutes=1)
        return [{"mid": mid, "last": last}] if held and held[0]["redacted_at"] else []

    ch = RecordingCH().on("FROM loom.memory FINAL", heads).on("FROM loom.audit_log", ended)
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        redacted_at = None if unscrubbed else NOW
        return SimpleNamespace(memory_id=memory_id, redacted_at=redacted_at) if target else None

    async def redact(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return SimpleNamespace(redacted=True, refused_head=False)

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(curation, "redact_version", redact)
    entry = _redaction(AFTER) | {"head_keeps": keeps}
    path = _record(tmp_path, entry)
    assert _run(path, apply=False, ch=copy.ch) == 0
    dry = capsys.readouterr().out
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert f"v4 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    # The dry run says what the apply does, but for what only the apply reads again.
    if not held:
        would = "skipped: the copy does not hold the version"
    elif held[0]["redacted_at"]:
        would = "skipped: redacted in the copy"
    elif head and keeps:
        would = status
    else:
        would = "would issue"
    assert f"v4 at {_iso(AFTER)}: {would}\n" in dry
    read = copy.ch.statements("AND (memory_id, version) IN")[0]
    assert read.params == {"org": "o", "pairs": [(entry["memory_id"], 4)]}
    if status == "issued":
        ((args, kwargs),) = calls
        assert args[0] == "o" and args[2] == 4
        assert kwargs == {
            "memory_id": entry["memory_id"],
            "reason": "leak",
            "redacted_by": "human:erin",
            "gated": False,
            "scrub_head": head,
        }
        (audit,) = [a for op, a in copy.audits if op == "memory.redact"]
        assert audit["subject"]["redacted_by"] == "human:erin" and audit["namespace"] == "n"
    else:
        assert calls == [] and copy.audits == []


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
    assert f"v5 at {_iso(AFTER)}: skipped: redacted in the copy" in out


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
        restore_carry.apply_record(path, POINT, apply=True, ch=copy.ch, other_deployment=True)
    )
    assert rc == 0 and copy.names() == ["memory.delete"]


def test_a_carried_erasure_with_a_later_checkpoint_in_the_copy_is_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The point is earlier than the backup's start, or the backup ran with the saga."""
    later = (POINT + timedelta(minutes=3)).replace(tzinfo=None)
    entry = _erasure(AFTER)
    ch = RecordingCH().on("max(last_checkpoint_at)", [{"erasure_id": entry["id"], "at": later}])
    copy = _Copy(monkeypatch, _copy(ch))
    assert _run(_record(tmp_path, entry), apply=False, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"checkpoint of erasure {entry['id']} at {_iso(POINT + timedelta(minutes=3))}" in out
    (read,) = copy.ch.statements("max(last_checkpoint_at)")
    assert read.params["ids"] == [entry["id"]] and read.params["point"] == POINT.replace(
        tzinfo=None
    )
    assert read.params["actor"] == f"process:cli:restore-carry/{_iso(NOW)}"


def test_a_batch_of_deletes_reads_the_copy_once_under_sequential_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A store's history of deletes is read against the copy a batch at a time, each
    read seeing the writes before it; a second delete of a key in one batch reads the
    tombstone the first wrote."""
    import server.memory.store as memory_repo
    from server.core.ch import sequential_reads_active

    copy = _Copy(monkeypatch, _copy())
    reads: list[tuple[int, bool]] = []
    head = _head(1)

    async def heads(keys: list[tuple[str, ...]], **kwargs: Any) -> dict[tuple[str, ...], Any]:
        reads.append((len(keys), sequential_reads_active() and kwargs["sequential"]))
        return {k: head for k in keys}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _delete(AFTER, "k1", 20))
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert reads == [(2, True)]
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
    """A removal made between the export and the stop would be lost with the restore."""
    ch = RecordingCH().on("FROM loom.worker_status", [{"n": 1}])
    out = tmp_path / "carry.jsonl"
    assert asyncio.run(restore_carry.export(ch, out)) == 2
    assert not out.exists() and "a worker reported a pass" in capsys.readouterr().err


def test_a_point_later_than_the_backup_is_refused_when_the_copy_lacks_an_erasure_it_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An erasure that completed well before the point is in a copy of a backup that
    started at it; one the copy holds no completed row of means the backup started
    earlier, and skipped it would serve its scope again."""
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND status = 'completed'", [])))
    entry = _erasure(BEFORE)
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 2
    err = capsys.readouterr().err
    assert "no completed ledger row of erasures that completed before" in err
    assert entry["id"] in err and "Check --point against the backup's own record" in err
    assert "or the copy lost their ledger rows" in err
    assert copy.issued == []


def test_a_point_past_the_erasure_window_carries_the_rest_when_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    old = NOW - timedelta(days=95)
    path = _record(tmp_path, _delete(AFTER))
    assert _run(path, apply=True, ch=copy.ch, point=old) == 2
    rc = asyncio.run(
        restore_carry.apply_record(path, old, apply=True, ch=copy.ch, past_window=True)
    )
    assert rc == 0 and copy.names() == ["memory.delete"]


def test_a_copy_that_is_the_copys_head_is_listed_as_the_apply_scrubs_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A redaction's scrub of its copies stops at the live head: a copy that is the
    copy's head is scrubbed by its own entry, in place. Two redactions of one memory in
    one second with other texts are two calls."""

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": m, "version": v, "served": '"a"'} for m, v in params["pairs"] if v == 5]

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
        ('"the text"', "skipped: the copy's head, whose text the store's head still serves"),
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
    from server.memory.app import curation

    exported = restore_carry._head_keeps("0", "c" * 64, '"the text"')
    assert exported == {"head_keeps": 0, "head_value": restore_carry._value_sha('"the text"')}
    assert restore_carry._head_keeps("0", "0", "") == {"head_keeps": 0, "head_value": ""}

    def heads(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": m, "version": v, "served": served} for m, v in params["pairs"]]

    copy = _Copy(monkeypatch, _copy(RecordingCH().on("FROM loom.memory FINAL", heads)))
    calls: list[dict[str, Any]] = []

    async def redact(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(redacted=True, refused_head=False)

    monkeypatch.setattr(curation, "redact_version", redact)
    entry = _redaction(AFTER) | {"sha": "0"} | exported
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert f"v4 at {_iso(AFTER)}: {status}\n" in capsys.readouterr().out
    assert [c["scrub_head"] for c in calls] == ([True] if status == "issued" else [])


def test_a_point_past_the_erasure_window_names_the_erasures_it_cannot_carry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Their refusals are carried, their deletes are not."""
    copy = _Copy(monkeypatch, _copy())
    old = NOW - timedelta(days=95)
    user = _refusal(AFTER) | {"scope_kind": "user_id", "scope_value": "u7"}
    space = _refusal(AFTER) | {"scope_kind": "namespace", "scope_value": "n9"}
    carried = _refusal(AFTER) | {"scope_kind": "user_id", "scope_value": "u1"}
    before = _refusal(old - timedelta(days=1)) | {"scope_kind": "user_id", "scope_value": "u0"}
    path = _record(tmp_path, user, space, carried, before, _erasure(AFTER))
    rc = asyncio.run(
        restore_carry.apply_record(path, old, apply=False, ch=copy.ch, past_window=True)
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "an erasure of o user_id u7 is not carried" in out
    assert "an erasure of o namespace n9 is not carried" in out
    assert " u1 " not in out and " u0 " not in out


def test_a_skipped_erasure_the_ledger_ttl_may_have_dropped_is_not_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copy = _Copy(monkeypatch, _copy(RecordingCH().on("AND status = 'completed'", [])))
    entry = _erasure(BEFORE) | {"requested_at": _iso(NOW - timedelta(days=89, hours=1))}
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    assert copy.ch.statements("AND status = 'completed'") == []


def test_a_dry_run_of_more_than_one_batch_remembers_what_it_would_tombstone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import server.memory.store as memory_repo

    copy = _Copy(monkeypatch, _copy())
    reads: list[int] = []

    async def heads(keys: list[tuple[str, ...]], **_: Any) -> dict[tuple[str, ...], Any]:
        reads.append(len(keys))
        return {k: _head(1) for k in keys}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    deletes = [_delete(AFTER, f"k{n}", 10) for n in range(501)]
    path = _record(tmp_path, *deletes, _delete(AFTER, "k0", 20))
    assert _run(path, apply=False, ch=copy.ch) == 0
    assert reads == [500, 2]
    out = capsys.readouterr().out
    assert out.count(": would issue") == 501
    assert f"m-k0 v20 at {_iso(AFTER)}: skipped: deleted in the copy" in out


def test_a_tombstone_that_fails_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _Copy(monkeypatch, _copy())
    copy.heads = {"k1": _head(1)}
    copy.fail = {"memory.delete"}
    path = _record(tmp_path, _delete(AFTER, "k1", 10), _delete(AFTER, "k1", 20))
    assert _run(path, apply=True, ch=copy.ch) == 1
    assert capsys.readouterr().out.count(": failed: RuntimeError") == 2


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
        return [{"mid": m, "version": v, "redacted_at": mark} for m, v in params["pairs"]]

    last = redacted_at + timedelta(minutes=1)
    done = [{"mid": entry["memory_id"], "last": last}] if ended else []
    ch = RecordingCH().on("FROM loom.audit_log", done).on("FROM loom.memory FINAL", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    import server.memory.store as memory_repo

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return SimpleNamespace(memory_id=memory_id, redacted_at=redacted_at)

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    assert _run(_record(tmp_path, entry), apply=True, ch=copy.ch) == 0
    out = capsys.readouterr().out
    assert f"v4 at {_iso(at)}: {status}\n" in out or (
        status.startswith("skipped") and at < POINT and " v4 " not in out
    )
    assert copy.names() == (["redaction"] if status == "issued" else [])
    (read,) = copy.ch.statements("FROM loom.audit_log")
    assert read.params == {"org": "o", "exported": NOW.replace(tzinfo=None)}


def test_a_version_an_applys_call_scrubbed_as_a_copy_is_ended_with_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An apply's redaction of v4 scrubbed v5, a copy of its text, and ended: a second
    apply reads v5 marked after the export with an apply's row of its memory after the
    mark, and leaves it."""
    marked = NOW + timedelta(minutes=1)

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mark = marked.replace(tzinfo=None)
        return [{"mid": m, "version": v, "redacted_at": mark} for m, v in params["pairs"]]

    named = _redaction(AFTER)
    last = [{"mid": named["memory_id"], "last": marked + timedelta(seconds=2)}]
    ch = RecordingCH().on("FROM loom.audit_log", last).on("FROM loom.memory FINAL", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))
    path = _record(tmp_path, named, named | {"version": 5})
    assert _run(path, apply=True, ch=copy.ch) == 0
    assert copy.names() == []
    assert capsys.readouterr().out.count(": skipped: redacted in the copy") == 2


def test_a_redaction_that_ended_after_the_point_by_the_stores_audit_runs_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A redaction marks its version first: one marked before the point that the store's
    audit row says ended after it may have left the derived rows unscrubbed in the copy."""
    import server.memory.store as memory_repo

    marked = BEFORE - timedelta(days=1)

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mark = marked.replace(tzinfo=None)
        return [{"mid": m, "version": v, "redacted_at": mark} for m, v in params["pairs"]]

    ch = RecordingCH().on("FROM loom.memory FINAL", [])
    copy = _Copy(monkeypatch, _copy(ch.on("AND (memory_id, version) IN", versions)))

    async def find(org: str, memory_id: str, version: int, **_: Any) -> Any:
        return SimpleNamespace(memory_id=memory_id, redacted_at=marked)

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


def test_a_second_apply_leaves_the_redactions_an_apply_ended_in_every_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The apply's audit rows are read for each org of a batch, and each org's versions
    are matched to its own."""
    marked = NOW + timedelta(minutes=1)

    def versions(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mark = marked.replace(tzinfo=None)
        return [{"mid": m, "version": v, "redacted_at": mark} for m, v in params["pairs"]]

    other = "00000000-0000-0000-0000-0000000000a2"
    ids = {"o": _redaction(AFTER)["memory_id"], "p": other}

    def ended(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": ids[params["org"]], "last": marked + timedelta(seconds=2)}]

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
        return SimpleNamespace(redacted=False, refused_head=True)

    monkeypatch.setattr(curation, "redact_version", refused)
    assert _run(_record(tmp_path, _redaction(AFTER)), apply=True, ch=copy.ch) == 1
    assert "failed: the version is the copy's head since it was read" in capsys.readouterr().out

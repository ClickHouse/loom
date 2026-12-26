"""The evidence pack as the stream route writes it: one JSON-lines file per section in the
plan's order, each file's digest and size in the manifest, the manifest signed by the key
read at signing, the audit row before the manifest, its signature and the central
directory leave the server, and no central directory for a pack that stopped."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from loom.compliance_verify import verify_pack

from server.insights.app import compliance as pack
from server.insights.app import compliance_routes as routes
from server.insights.domain.compliance import (
    FORMAT,
    INTEGRITY_STATEMENT,
    MANIFEST_SENTENCES,
    SCOPE,
    ZIP_TIME,
    note_body,
)
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._evidence_pack import (
    capture,
    hold_of,
    local_entries,
    pack_bytes,
    plan_of,
    stream,
)

AUDIT = [
    {"ts": "2026-01-02T00:00:00.000Z", "event_type": "memory.set", "org": "acme", "actor": "a"},
    {"ts": "2026-01-03T00:00:00.000Z", "event_type": "memory.delete", "org": "acme", "actor": "b"},
]
SUMMARY = [{"day": "2026-01-02", "namespace": "team", "operation": "memory.get", "receipts": 3}]
CREATED = datetime(2026, 2, 1, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "utc_now", lambda: CREATED)


def _write(tmp_path: Path, data: bytes, name: str = "pack.zip") -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


async def test_a_pack_holds_each_section_in_order_with_its_digest(monkeypatch, tmp_path):
    keys = fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    plan = plan_of(["audit", "reads_summary", "erasures"])
    data = await pack_bytes(
        plan, {"audit": [AUDIT[:1], AUDIT[1:]], "reads_summary": [SUMMARY], "erasures": []}
    )
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        assert names == [
            "audit.jsonl",
            "reads_summary.jsonl",
            "erasures.jsonl",
            "manifest.json",
            "manifest.sig",
        ]
        audit_lines = z.read("audit.jsonl")
        manifest_raw = z.read("manifest.json")
        note = z.read("manifest.sig").decode()
        infos = z.infolist()
    assert audit_lines == b"".join(pack.json_line(r) for r in AUDIT)
    manifest = json.loads(manifest_raw)
    assert manifest_raw.endswith(b"\n") and manifest_raw.count(b"\n") == 1
    assert manifest["files"][0] == {
        "name": "audit.jsonl",
        "sha256": hashlib.sha256(audit_lines).hexdigest(),
        "bytes": len(audit_lines),
    }
    assert manifest["files"][2] == {
        "name": "erasures.jsonl",
        "sha256": hashlib.sha256(b"").hexdigest(),
        "bytes": 0,
    }
    assert manifest["format"] == FORMAT and manifest["scope"] == SCOPE
    assert manifest["scope_statement"] == MANIFEST_SENTENCES["org_admin"]
    assert manifest["integrity_statement"] == INTEGRITY_STATEMENT
    assert manifest["window"] == {
        "since": "2026-01-01T00:00:00.000Z",
        "until": "2026-02-01T00:00:00.000Z",
    }
    assert manifest["key_id"] == keys.kids[0]
    assert manifest["key_history"] == [{"kid": keys.kids[0], "vkey": keys.vkey(0)}]
    body = note_body(hashlib.sha256(manifest_raw).hexdigest())
    assert note.startswith(body + "\n\u2014 loom.audit ")
    # No wall clock in the archive, and every entry its owner's alone.
    assert {i.date_time for i in infos} == {ZIP_TIME}
    assert {i.external_attr >> 16 for i in infos} == {0o100600}
    assert verify_pack(_write(tmp_path, data)).code == 0
    # The audit row, written before the manifest left the server, names it and the size.
    assert [e for e, _ in got.audit] == ["compliance.exported"]
    subject = got.audit[0][1]
    assert subject["manifest_sha256"] == hashlib.sha256(manifest_raw).hexdigest()
    assert subject["key_id"] == keys.kids[0] and subject["export_id"] == "e-1"
    assert subject["bytes"] == len(data)
    assert [r["state"] for r in got.rows] == ["done"]
    assert got.rows[0]["manifest_sha256"] == subject["manifest_sha256"]


async def test_two_exports_of_the_same_rows_are_the_same_bytes(monkeypatch):
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    plan = plan_of(["audit"])
    first = await pack_bytes(plan, {"audit": [AUDIT]})
    second = await pack_bytes(plan, {"audit": [AUDIT]})
    # Ed25519 signs deterministically: the same manifest gives the same note.
    assert first == second


def test_a_line_is_sorted_compact_json() -> None:
    row = {"b": 1, "a": "é", "t": "2026-01-02T03:04:05.678Z"}
    assert pack.json_line(row) == '{"a":"é","b":1,"t":"2026-01-02T03:04:05.678Z"}\n'.encode()


def test_a_value_that_is_no_json_fails_loudly() -> None:
    # Every reader hands on JSON values; a datetime would be a reader's bug, not a line.
    with pytest.raises(TypeError):
        pack.json_line({"t": datetime(2026, 1, 2, tzinfo=UTC)})


async def test_a_read_that_fails_on_a_later_page_leaves_no_manifest(monkeypatch, tmp_path):
    fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    plan = plan_of(["audit", "erasures"])
    hold = hold_of(plan, {"audit": [AUDIT[:1], RuntimeError("store down")], "erasures": []})
    data, error = await stream(hold)
    assert isinstance(error, pack.PackAborted)
    assert (error.reason, error.section) == ("section_failed", "audit")
    assert data and b"manifest.json" not in data
    # No central directory: the pack never verifies, and says it is incomplete.
    result = verify_pack(_write(tmp_path, data))
    assert result.code == 2 and "incomplete" in result.message
    assert got.audit == [] and got.rows == []
    assert not hold.finished
    assert not hold.lease.released  # the stream's own failure path gives it back


async def test_the_lease_is_given_back_after_the_done_row_before_the_body_ends(monkeypatch):
    """A client reads the response's end only once the body has ended, so the org is free
    for its next export by then; the done row is written while the lease still holds."""
    fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    hold = hold_of(plan_of(["audit"]), {"audit": [AUDIT]})
    rows_at_release: list[list[str]] = []

    async def release() -> None:
        rows_at_release.append([r["state"] for r in got.rows])

    monkeypatch.setattr(hold.lease, "release", release)
    data, error = await stream(hold)
    assert error is None and data
    assert rows_at_release == [["done"]]


async def test_a_pack_that_grows_past_max_bytes_stops(monkeypatch, tmp_path):
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    rows = [{"i": i, "text": hashlib.sha256(str(i).encode()).hexdigest()} for i in range(4000)]
    plan = plan_of(["audit"], max_bytes=64 * 1024)
    data, error = await stream(hold_of(plan, {"audit": [rows[:2000], rows[2000:]]}))
    assert isinstance(error, pack.PackAborted) and error.reason == "pack_too_large"
    assert len(data) <= 64 * 1024
    assert verify_pack(_write(tmp_path, data)).code == 2


async def test_an_unaudited_pack_holds_no_signature_to_rebuild(monkeypatch, tmp_path):
    """The audit insert fails: the client has every section file but no manifest and no
    signature, so a central directory rebuilt from the local entries still never
    verifies."""
    fake_audit_key(monkeypatch)
    got = capture(monkeypatch, audit_fails=True)
    data, error = await stream(hold_of(plan_of(["audit"]), {"audit": [AUDIT]}))
    assert isinstance(error, pack.PackAborted) and error.reason == "audit_failed"
    assert verify_pack(_write(tmp_path, data)).code == 2
    entries = local_entries(data)
    assert list(entries) == ["audit.jsonl"]
    assert entries["audit.jsonl"] == b"".join(pack.json_line(r) for r in AUDIT)
    rebuilt = io.BytesIO()
    with zipfile.ZipFile(rebuilt, "w") as z:
        for name, body in entries.items():
            z.writestr(name, body)
    result = verify_pack(_write(tmp_path, rebuilt.getvalue(), "rebuilt.zip"))
    assert result.code == 2 and "no manifest" in result.message
    assert got.rows == []


async def test_the_signature_leaves_only_after_the_audit_row(monkeypatch):
    """A client that stops reading at any byte before the audit row holds no manifest
    and no signature: they leave the server with the central directory, after it."""
    fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    plan = plan_of(["audit", "erasures"])
    hold = hold_of(plan, {"audit": [AUDIT[:1], AUDIT[1:]], "erasures": []})
    out = bytearray()
    sent_at_audit: list[bytes] = []
    emit_strict = routes.audit.emit_strict

    async def audited(event_type: str, **kw):
        sent_at_audit.append(bytes(out))
        return await emit_strict(event_type, **kw)

    monkeypatch.setattr(routes.audit, "emit_strict", audited)
    async for chunk in routes._body(hold):
        out += chunk
    [before] = sent_at_audit
    assert set(local_entries(before)) == {"audit.jsonl", "erasures.jsonl"}
    assert b"manifest" not in before
    assert set(local_entries(bytes(out))) == {
        "audit.jsonl",
        "erasures.jsonl",
        "manifest.json",
        "manifest.sig",
    }
    assert [e for e, _ in got.audit] == ["compliance.exported"]


async def test_the_scope_statement_is_the_roles_whatever_the_org(monkeypatch):
    """The same bytes for every org of a role, whatever namespaces it holds; another
    sentence for the other role."""
    fake_audit_key(monkeypatch)
    capture(monkeypatch)

    async def statement(org: str, role) -> str:
        data = await pack_bytes(plan_of(["erasures"], org=org, role=role), {"erasures": []})
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            manifest = json.loads(z.read("manifest.json"))
        assert manifest["role"] == role
        return manifest["scope_statement"]

    acme = await statement("acme", "org_admin")
    assert acme == MANIFEST_SENTENCES["org_admin"] == await statement("globex", "org_admin")
    platform = await statement("acme", "platform_admin")
    assert platform == MANIFEST_SENTENCES["platform_admin"] != acme


def test_the_note_body_names_the_format_and_the_digest() -> None:
    assert note_body("ab" * 32) == f"{FORMAT}\nsha256:{'ab' * 32}\n"

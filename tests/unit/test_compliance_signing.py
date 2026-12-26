"""The key that signs a pack is the one read at signing: a rotation between the plan and
the signature names the new key in the manifest, the `compliance.exported` audit row, the
export's row and the note alike, and the pack verifies under it."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from loom.compliance_verify import verify_pack

from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._evidence_pack import capture, pack_bytes, plan_of

AUDIT = [{"ts": "2026-01-02T00:00:00.000Z", "event_type": "memory.set", "org": "acme"}]


def _write(tmp_path: Path, data: bytes) -> str:
    path = tmp_path / "pack.zip"
    path.write_bytes(data)
    return str(path)


async def test_the_manifest_names_the_key_read_at_signing(monkeypatch, tmp_path):
    """A rotation between the plan and the signature: the manifest, the audit row, the
    export row and the note all name the key that signed."""
    keys = fake_audit_key(monkeypatch)
    got = capture(monkeypatch)
    plan = plan_of(["audit"])
    assert plan.key_id == keys.kids[0]
    keys.rotate()
    data = await pack_bytes(plan, {"audit": [AUDIT]})
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        manifest = json.loads(z.read("manifest.json"))
    assert manifest["key_id"] == keys.kids[1]
    assert [h["kid"] for h in manifest["key_history"]] == keys.kids
    assert keys.signed_with == [keys.kids[1]]
    assert got.audit[0][1]["key_id"] == keys.kids[1]
    assert got.rows[0]["key_id"] == keys.kids[1]
    result = verify_pack(_write(tmp_path, data))
    assert (result.code, result.kid) == (0, keys.kids[1])

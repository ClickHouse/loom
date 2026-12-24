"""`loom compliance verify` checks a pack offline: exit 0 for a pack as written, 1 for one
altered or signed by a key outside its history (or outside the keys pinned), 2 for one cut
short or unreadable. A signed-note verifier written here from the note format, apart from
the SDK's, agrees with it on every pack the server writes."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import socket
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from loom import cli as sdk_cli
from loom.compliance_verify import MANIFEST_MAX, NEEDS_CRYPTOGRAPHY, note_body, verify_pack

from tests.unit._audit_key_fake import FakeAuditKeys, fake_audit_key
from tests.unit._evidence_pack import capture, pack_bytes, plan_of

ROWS = [{"ts": "2026-01-02T00:00:00.000Z", "event_type": "memory.set", "org": "acme"}]


def c2sp_verify(note: str, vkey: str) -> bool:
    """A signed note verified against one verifier key, from the note format alone: the
    key's name, hash and Ed25519 public key; the body up to the last blank line; one
    signature line by that key whose signature holds over the body."""
    name, hash_hex, encoded = vkey.split("+", 2)  # base64 holds "+" too
    raw = base64.b64decode(encoded)
    assert raw[0] == 1 and len(raw) == 33
    key_hash = hashlib.sha256(name.encode() + b"\n" + raw).digest()[:4]
    assert key_hash.hex() == hash_hex
    split = note.rindex("\n\n")
    body, lines = note[: split + 1], note[split + 2 :].splitlines()
    for line in lines:
        dash, signer, sig64 = line.split(" ")
        sig = base64.b64decode(sig64)
        if dash != "\u2014" or signer != name or sig[:4] != key_hash:
            continue
        try:
            Ed25519PublicKey.from_public_bytes(raw[1:]).verify(sig[4:], body.encode())
        except InvalidSignature:
            return False
        return True
    return False


async def _pack(monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys | None = None) -> bytes:
    if keys is None:
        keys = fake_audit_key(monkeypatch)
    capture(monkeypatch)
    return await pack_bytes(plan_of(["audit", "erasures"]), {"audit": [ROWS], "erasures": []})


def _members(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}


def _zip(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return out.getvalue()


def _resigned(members: dict[str, bytes], manifest: dict[str, Any], keys: FakeAuditKeys) -> bytes:
    """The pack with `manifest` in place of its own, signed by `keys`' first key, as anyone
    holding a key can make one."""
    raw = (json.dumps(manifest, sort_keys=True) + "\n").encode()
    note = keys.sign_with(note_body(hashlib.sha256(raw).hexdigest()), 0)
    return _zip({**members, "manifest.json": raw, "manifest.sig": note.encode()})


def _check(tmp_path: Path, data: bytes, *trusted: str) -> tuple[int, str]:
    path = tmp_path / "pack.zip"
    path.write_bytes(data)
    result = verify_pack(str(path), trusted_keys=trusted)
    return result.code, result.message


async def test_a_pack_as_written_verifies_here_and_by_the_note_format(monkeypatch, tmp_path):
    keys = fake_audit_key(monkeypatch)
    data = await _pack(monkeypatch, keys)
    code, message = _check(tmp_path, data)
    assert code == 0 and message.startswith("verified: 2 files") and keys.kids[0] in message
    members = _members(data)
    manifest = json.loads(members["manifest.json"])
    note = members["manifest.sig"].decode()
    assert f"sha256:{hashlib.sha256(members['manifest.json']).hexdigest()}\n" in note
    assert c2sp_verify(note, manifest["key_history"][0]["vkey"])
    assert c2sp_verify(note, keys.vkey(0))


async def test_an_altered_file_exits_1_naming_it(monkeypatch, tmp_path):
    members = _members(await _pack(monkeypatch))
    members["audit.jsonl"] = members["audit.jsonl"].replace(b"memory.set", b"memory.get")
    code, message = _check(tmp_path, _zip(members))
    assert code == 1 and message.startswith("audit.jsonl was changed")


async def test_a_byte_changed_inside_the_archive_exits_1(monkeypatch, tmp_path):
    data = bytearray(await _pack(monkeypatch))
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as z:
        info = z.getinfo("audit.jsonl")
    # The first byte of the entry's compressed data, past its local header (30 bytes,
    # the name, and the extra field whose length the header holds at offset 28).
    at = info.header_offset
    start = at + 30 + int.from_bytes(data[at + 26 : at + 28], "little")
    start += int.from_bytes(data[at + 28 : at + 30], "little")
    data[start] ^= 0xFF
    code, message = _check(tmp_path, bytes(data))
    assert code == 1 and "audit.jsonl" in message


async def test_a_member_named_twice_exits_1_naming_it(monkeypatch, tmp_path):
    """An altered copy beside the original: a reader takes one, a zip viewer may show the
    other, so the pack is refused whichever copy matches the manifest."""
    members = _members(await _pack(monkeypatch))
    altered = members["audit.jsonl"].replace(b"memory.set", b"memory.get")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z, pytest.warns(UserWarning, match="Duplicate name"):
        z.writestr("audit.jsonl", altered)
        for name, data in members.items():
            z.writestr(name, data)
    code, message = _check(tmp_path, out.getvalue())
    assert code == 1 and message == "audit.jsonl is in the pack more than once"


async def test_a_section_file_is_hashed_in_chunks_never_read_whole(monkeypatch, tmp_path):
    data = await _pack(monkeypatch)
    read = zipfile.ZipExtFile.read

    def chunked(self: zipfile.ZipExtFile, n: int | None = -1) -> bytes:
        assert 0 < (n or -1) <= MANIFEST_MAX + 1, self.name
        return read(self, n)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", chunked)
    assert _check(tmp_path, data)[0] == 0


def _flagged(data: bytes, name: str, flags: int) -> bytes:
    """The pack with `flags` set on member `name` in its central directory entry, where
    the reader takes them from."""
    out = bytearray(data)
    entry = data.find(b"PK\x01\x02")
    while True:
        length = int.from_bytes(data[entry + 28 : entry + 30], "little")
        if data[entry + 46 : entry + 46 + length] == name.encode():
            break
        entry = data.find(b"PK\x01\x02", entry + 4)
    out[entry + 8] |= flags
    return bytes(out)


@pytest.mark.parametrize(
    ("name", "flags"),
    [("audit.jsonl", 0x01), ("audit.jsonl", 0x20), ("manifest.json", 0x01)],
    ids=["encrypted", "a flag the reader lacks", "an encrypted manifest"],
)
async def test_a_member_this_reader_cannot_open_exits_2_naming_it(
    monkeypatch, tmp_path, name, flags
):
    """A handed-over pack is untrusted: a member flagged encrypted or carrying a flag the
    reader lacks gives the one-line result, never a traceback."""
    data = _flagged(await _pack(monkeypatch), name, flags)
    assert _check(tmp_path, data) == (
        2,
        f"{name} cannot be read here: it is encrypted or compressed by a method this reader lacks",
    )


async def test_a_member_of_another_method_is_never_decoded(monkeypatch, tmp_path):
    """Only deflate and stored members are opened: another method's decoder, whose errors
    are its own, never runs on a pack someone hands over."""
    members = _members(await _pack(monkeypatch))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            method = zipfile.ZIP_BZIP2 if name == "audit.jsonl" else zipfile.ZIP_DEFLATED
            z.writestr(name, data, compress_type=method)
    opened = zipfile.ZipFile.open

    def never_bzip2(self: zipfile.ZipFile, name, *args, **kwargs):
        assert name != "audit.jsonl", "a bzip2 member was decoded"
        return opened(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", never_bzip2)
    assert _check(tmp_path, out.getvalue()) == (
        2,
        "audit.jsonl cannot be read here: it is encrypted or compressed by a method this"
        " reader lacks",
    )


async def test_a_stored_member_with_the_same_bytes_verifies(monkeypatch, tmp_path):
    """A pack zipped again with its files stored as is still holds the bytes signed."""
    members = _members(await _pack(monkeypatch))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    assert _check(tmp_path, out.getvalue())[0] == 0


async def test_an_altered_manifest_exits_1(monkeypatch, tmp_path):
    members = _members(await _pack(monkeypatch))
    manifest = json.loads(members["manifest.json"])
    manifest["window"]["since"] = "2025-01-01T00:00:00.000Z"
    members["manifest.json"] = (json.dumps(manifest, sort_keys=True) + "\n").encode()
    code, message = _check(tmp_path, _zip(members))
    assert code == 1 and message.startswith("manifest.json was changed")


@pytest.mark.parametrize(
    "fields",
    [
        {"key_history": 5},
        {"key_history": [{"kid": "ak-other", "vkey": 5}]},
        {"files": 5},
        {"files": [{"name": "audit.jsonl", "bytes": "61", "sha256": ""}]},
        {"window": "x"},
    ],
    ids=["history", "history entry", "files", "file entry", "window"],
)
async def test_a_manifest_of_another_shape_exits_1_naming_it(monkeypatch, tmp_path, fields):
    """A pack someone hands over may hold any JSON its own key signs: a field of another
    type gives the one-line result, never a traceback."""
    members = _members(await _pack(monkeypatch))
    other = FakeAuditKeys(1)
    manifest = json.loads(members["manifest.json"])
    manifest |= {"key_history": [{"kid": "ak-other", "vkey": other.vkey(0)}], **fields}
    assert _check(tmp_path, _resigned(members, manifest, other)) == (
        1,
        "manifest.json is malformed: a field is missing or of another type",
    )


@pytest.mark.parametrize("raw", [b"not json", b"[" * 100_000], ids=["text", "nested"])
async def test_a_manifest_that_is_not_json_exits_1(monkeypatch, tmp_path, raw):
    members = _members(await _pack(monkeypatch))
    assert _check(tmp_path, _zip({**members, "manifest.json": raw})) == (
        1,
        "manifest.json is not JSON",
    )


@pytest.mark.parametrize("name", ["manifest.json", "manifest.sig"])
async def test_a_manifest_longer_than_an_export_writes_is_never_inflated_whole(
    monkeypatch, tmp_path, name
):
    """A few KiB that inflate past the bound: refused once the bound is read, so a pack
    built to inflate to gigabytes never fills the verifier's memory."""
    members = _members(await _pack(monkeypatch))
    data = _zip({**members, name: b" " * (MANIFEST_MAX * 4)})
    read = zipfile.ZipExtFile.read
    sizes: list[int] = []

    def counted(self: zipfile.ZipExtFile, n: int | None = -1) -> bytes:
        out = read(self, n)
        sizes.append(len(out))
        return out

    monkeypatch.setattr(zipfile.ZipExtFile, "read", counted)
    assert _check(tmp_path, data) == (1, f"{name} is longer than an export writes")
    assert max(sizes) == MANIFEST_MAX + 1


async def test_a_file_the_manifest_does_not_list_exits_1(monkeypatch, tmp_path):
    members = _members(await _pack(monkeypatch))
    members["extra.jsonl"] = b"{}\n"
    assert _check(tmp_path, _zip(members)) == (1, "extra.jsonl is not listed in the manifest")


async def test_a_signature_by_a_key_outside_the_history_exits_1(monkeypatch, tmp_path):
    members = _members(await _pack(monkeypatch))
    note = members["manifest.sig"].decode()
    body = note[: note.rindex("\n\n") + 1]
    members["manifest.sig"] = FakeAuditKeys(1).sign_with(body, 0).encode()
    code, message = _check(tmp_path, _zip(members))
    assert code == 1 and "not signed by a key of the pack's key history" in message


async def test_a_history_rewritten_to_another_key_fails_only_the_pinned_check(
    monkeypatch, tmp_path
):
    """Whoever rewrites the history and signs again makes a pack that checks against its
    own history: `--trusted-key` with the deployment's key is what refuses it."""
    keys = fake_audit_key(monkeypatch)
    members = _members(await _pack(monkeypatch, keys))
    other = FakeAuditKeys(1)
    manifest = json.loads(members["manifest.json"])
    manifest["key_history"] = [{"kid": "ak-other", "vkey": other.vkey(0)}]
    forged = _resigned(members, manifest, other)
    assert _check(tmp_path, forged)[0] == 0
    code, message = _check(tmp_path, forged, keys.vkey(0))
    assert code == 1 and "not among the keys you pinned" in message


async def test_packs_verify_across_a_rotation(monkeypatch, tmp_path):
    keys = fake_audit_key(monkeypatch)
    before = await _pack(monkeypatch, keys)
    keys.rotate()
    after = await _pack(monkeypatch, keys)
    assert _check(tmp_path, before)[0] == 0
    assert _check(tmp_path, after)[0] == 0
    # Each pins the key that signed it.
    assert _check(tmp_path, before, keys.vkey(0))[0] == 0
    assert _check(tmp_path, after, keys.vkey(1))[0] == 0
    assert _check(tmp_path, after, keys.vkey(0))[0] == 1
    history = json.loads(_members(after)["manifest.json"])["key_history"]
    assert [h["vkey"] for h in history] == [keys.vkey(0), keys.vkey(1)]


async def test_a_pack_cut_short_exits_2(monkeypatch, tmp_path):
    data = await _pack(monkeypatch)
    code, message = _check(tmp_path, data[: len(data) // 2])
    assert code == 2 and "incomplete" in message


async def test_a_pack_without_its_signature_exits_2(monkeypatch, tmp_path):
    members = _members(await _pack(monkeypatch))
    del members["manifest.sig"]
    assert _check(tmp_path, _zip(members)) == (2, "incomplete pack: it has no manifest")


def test_a_file_that_is_no_zip_exits_2(tmp_path):
    assert _check(tmp_path, b"not a zip")[0] == 2
    assert verify_pack(str(tmp_path / "missing.zip")).code == 2


async def test_verify_needs_no_network(monkeypatch, tmp_path):
    data = await _pack(monkeypatch)

    def refuse(*args, **kwargs):
        raise AssertionError("verify opened a socket")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    assert _check(tmp_path, data)[0] == 0


async def test_verify_without_cryptography_says_what_to_install(monkeypatch, tmp_path):
    data = await _pack(monkeypatch)
    monkeypatch.setitem(sys.modules, "cryptography.exceptions", None)
    assert _check(tmp_path, data) == (2, NEEDS_CRYPTOGRAPHY)


async def test_the_command_exits_with_the_result(monkeypatch, tmp_path, capsys):
    keys = fake_audit_key(monkeypatch)
    path = tmp_path / "pack.zip"
    path.write_bytes(await _pack(monkeypatch, keys))
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    assert sdk_cli.main(["compliance", "verify", str(path)]) == 0
    assert capsys.readouterr().out.startswith("verified: ")
    other = FakeAuditKeys(1).vkey(0)
    assert sdk_cli.main(["compliance", "verify", str(path), "--trusted-key", other]) == 1
    assert "not among the keys you pinned" in capsys.readouterr().err
    assert sdk_cli.main(["compliance", "verify", str(path), "--trusted-key", keys.vkey(0)]) == 0

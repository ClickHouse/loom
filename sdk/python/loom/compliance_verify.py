"""Checks an evidence pack offline: no token, no configuration, no network.

A pack is a zip of JSON-lines files, `manifest.json` (each file's sha256 and size, the
window, the signing key's id and the audit key's public-key history) and `manifest.sig`,
a signed note (https://c2sp.org/signed-note) whose body names the manifest's sha256. The
check verifies the note under a key of the history (or of the keys pinned), the manifest's
digest and every file's digest and size, and that the zip holds nothing else.

Exit codes: 0 verified, 1 the pack was altered or is signed by another key, 2 the pack is
incomplete or unreadable (an export cut short has no central directory).

Uses the standard library and the `cryptography` package (`clickhouse-loom[compliance]`),
imported only when a signature is checked.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import zipfile
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import IO, Any, Final

EXIT_VERIFIED, EXIT_INVALID, EXIT_UNREADABLE = 0, 1, 2
FORMAT: Final = "loom-evidence-pack/1"
MANIFEST: Final = "manifest.json"
SIGNATURE: Final = "manifest.sig"
_SIG_PREFIX: Final = "\u2014 "  # an em dash and a space open each signature line
_ED25519: Final = b"\x01"
_CHUNK: Final = 1 << 20  # a member is hashed a MiB at a time, never read whole
# manifest.json and manifest.sig are read whole, up to this: an export writes a few KiB.
MANIFEST_MAX: Final = 4 << 20
NEEDS_CRYPTOGRAPHY: Final = (
    "loom compliance verify needs the cryptography package: install clickhouse-loom[compliance]"
)


@dataclass(frozen=True)
class Result:
    code: int
    message: str
    file: str = ""
    kid: str = ""
    vkey: str = ""


def note_body(manifest_sha256: str) -> str:
    return f"{FORMAT}\nsha256:{manifest_sha256}\n"


def _key_hash(name: str, public: bytes) -> int:
    digest = hashlib.sha256(name.encode() + b"\n" + _ED25519 + public).digest()
    return int.from_bytes(digest[:4], "big")


def _parse_vkey(text: str) -> tuple[str, int, bytes] | None:
    """(name, key hash, public key) of a well-formed Ed25519 verifier key, else None."""
    name, _, rest = text.partition("+")
    hash_hex, _, encoded = rest.partition("+")
    try:
        raw = base64.b64decode(encoded, validate=True)
        stated = int(hash_hex, 16)
    except ValueError:
        return None
    if not name or len(hash_hex) != 8 or raw[:1] != _ED25519 or len(raw) != 33:
        return None
    public = raw[1:]
    if stated != _key_hash(name, public):
        return None
    return name, stated, public


def _signature_lines(note: str) -> tuple[str, list[str]] | None:
    """The note's body and its signature lines, split at the blank line before them."""
    split = note.rfind("\n\n")
    if split < 0 or not note.endswith("\n"):
        return None
    lines = note[split + 2 : -1].split("\n")
    if not lines or not all(line.startswith(_SIG_PREFIX) for line in lines):
        return None
    return note[: split + 1], lines


def _signer(body: str, lines: list[str], history: list[tuple[str, str]]) -> tuple[str, str] | None:
    """(kid, vkey) of the history key that signed `body`: at least one line verifies under
    a history key and no line by a history key fails. None otherwise."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys: dict[tuple[str, int], tuple[str, str, Any]] = {}
    for kid, vkey in history:
        parsed = _parse_vkey(vkey)
        if parsed is not None:
            name, khash, public = parsed
            keys[(name, khash)] = (kid, vkey, Ed25519PublicKey.from_public_bytes(public))
    signed: tuple[str, str] | None = None
    for line in lines:
        name, _, encoded = line[len(_SIG_PREFIX) :].partition(" ")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            return None
        if len(raw) != 68:
            return None
        key = keys.get((name, int.from_bytes(raw[:4], "big")))
        if key is None:
            continue  # a line by a key outside the history, as the note format allows
        try:
            key[2].verify(raw[4:], body.encode())
        except InvalidSignature:
            return None
        signed = signed or (key[0], key[1])
    return signed


class _Unchecked(Exception):
    """A member that could not be checked, and the pack's result for it."""

    def __init__(self, result: Result) -> None:
        super().__init__(result.message)
        self.result = result


# Members whose decoders raise only on bytes that do not read back as written: the
# method of every member an export writes (deflate), and of a member stored as is.
_METHODS: Final = (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
# A broken CRC or stream: the member was changed inside the archive.
_BROKEN: Final = (zipfile.BadZipFile, zlib.error, EOFError)
# An encrypted member (RuntimeError) or a flag this reader lacks (NotImplementedError).
_SEALED: Final = (RuntimeError, NotImplementedError)


def _unreadable(name: str) -> _Unchecked:
    return _Unchecked(
        Result(
            EXIT_UNREADABLE,
            f"{name} cannot be read here: it is encrypted or compressed by a method this"
            " reader lacks",
            name,
        )
    )


@contextlib.contextmanager
def _member(pack: zipfile.ZipFile, name: str) -> Iterator[IO[bytes]]:
    """The member opened for reading; _Unchecked when it is changed or cannot be read. No
    decoder but deflate's and a stored member's runs on a pack someone hands over."""
    if pack.getinfo(name).compress_type not in _METHODS:
        raise _unreadable(name)
    try:
        with pack.open(name) as member:
            yield member
    except _BROKEN as e:
        raise _Unchecked(
            Result(EXIT_INVALID, f"{name} was changed: it does not read back", name)
        ) from e
    except _SEALED as e:
        raise _unreadable(name) from e


def _read(pack: zipfile.ZipFile, name: str) -> bytes:
    """A member an export writes small, inflated no further than `MANIFEST_MAX`."""
    with _member(pack, name) as member:
        data = member.read(MANIFEST_MAX + 1)
    if len(data) > MANIFEST_MAX:
        raise _Unchecked(Result(EXIT_INVALID, f"{name} is longer than an export writes", name))
    return data


def _digest(pack: zipfile.ZipFile, name: str) -> tuple[str, int]:
    """The member's sha256 and size, read in chunks: a section file can be larger than
    memory."""
    digest, size = hashlib.sha256(), 0
    with _member(pack, name) as member:
        while chunk := member.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _typed(entry: Any, **types: type) -> bool:
    return isinstance(entry, dict) and all(isinstance(entry.get(k), t) for k, t in types.items())


def _well_formed(manifest: dict[str, Any]) -> bool:
    """Whether every field the check reads has the type an export writes it with. The key
    history is read before any signature is checked, and anyone can sign a pack with a key
    they put in it."""
    history, files = manifest.get("key_history"), manifest.get("files")
    return (
        isinstance(history, list)
        and all(_typed(e, kid=str, vkey=str) for e in history)
        and isinstance(files, list)
        and all(_typed(e, name=str, bytes=int, sha256=str) for e in files)
        and isinstance(manifest.get("window"), dict)
    )


def verify_pack(path: str, *, trusted_keys: Sequence[str] = ()) -> Result:
    """Check the pack at `path`; `trusted_keys` (verifier keys) narrows the keys a valid
    signature may be by."""
    try:
        with zipfile.ZipFile(path) as pack:
            return _verify(pack, trusted_keys)
    except _Unchecked as e:
        return e.result
    except (zipfile.BadZipFile, OSError, EOFError):
        return Result(
            EXIT_UNREADABLE,
            "incomplete or unreadable pack: no central directory (an export cut short leaves none)",
        )
    except ImportError:
        return Result(EXIT_UNREADABLE, NEEDS_CRYPTOGRAPHY)


def _verify(pack: zipfile.ZipFile, trusted_keys: Sequence[str]) -> Result:
    names = pack.namelist()
    seen: set[str] = set()
    for name in names:
        if name in seen:
            # A reader takes one of the copies, a zip viewer may show another.
            return Result(EXIT_INVALID, f"{name} is in the pack more than once", name)
        seen.add(name)
    if MANIFEST not in names or SIGNATURE not in names:
        return Result(EXIT_UNREADABLE, "incomplete pack: it has no manifest")
    manifest_bytes = _read(pack, MANIFEST)
    try:
        manifest = json.loads(manifest_bytes)
    except (ValueError, RecursionError):  # RecursionError: nested deeper than the parser goes
        return Result(EXIT_INVALID, "manifest.json is not JSON", file=MANIFEST)
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        return Result(EXIT_UNREADABLE, f"not an evidence pack of format {FORMAT}", file=MANIFEST)
    if not _well_formed(manifest):
        return Result(
            EXIT_INVALID,
            "manifest.json is malformed: a field is missing or of another type",
            MANIFEST,
        )
    try:
        note = _read(pack, SIGNATURE).decode()
    except UnicodeDecodeError:
        return Result(EXIT_INVALID, "manifest.sig is not a signed note", file=SIGNATURE)
    split = _signature_lines(note)
    if split is None:
        return Result(EXIT_INVALID, "manifest.sig is not a signed note", file=SIGNATURE)
    body, lines = split
    if body != note_body(hashlib.sha256(manifest_bytes).hexdigest()):
        return Result(
            EXIT_INVALID, "manifest.json was changed: its digest is not the one signed", MANIFEST
        )
    # The import that needs `cryptography`; ImportError is answered by the caller.
    history = [(entry["kid"], entry["vkey"]) for entry in manifest["key_history"]]
    signer = _signer(body, lines, history)
    if signer is None:
        return Result(
            EXIT_INVALID,
            "manifest.sig is not signed by a key of the pack's key history",
            file=SIGNATURE,
        )
    kid, vkey = signer
    if trusted_keys and vkey not in trusted_keys:
        return Result(
            EXIT_INVALID,
            f"signed by key {kid}, which is not among the keys you pinned",
            file=SIGNATURE,
            kid=kid,
            vkey=vkey,
        )
    listed: set[str] = set()
    for entry in manifest["files"]:
        name = entry["name"]
        listed.add(name)
        if name not in names:
            return Result(EXIT_INVALID, f"{name} is listed in the manifest but missing", name)
        sha256, size = _digest(pack, name)
        if size != entry["bytes"] or sha256 != entry["sha256"]:
            return Result(EXIT_INVALID, f"{name} was changed: its digest or size differs", name)
    for name in names:
        if name not in listed and name not in (MANIFEST, SIGNATURE):
            return Result(EXIT_INVALID, f"{name} is not listed in the manifest", name)
    window = manifest["window"]
    return Result(
        EXIT_VERIFIED,
        f"verified: {len(listed)} files, window {window.get('since')}..{window.get('until')},"
        f" org {manifest.get('org')}, signed by {kid}",
        kid=kid,
        vkey=vkey,
    )

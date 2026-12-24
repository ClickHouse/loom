"""Addresses as links and aliases name them: the canonical form, the 64-bit address key,
entity and person addresses, the percent-encoded addresses of decisions and agents'
findings, the endpoint token a relation check reads for an end, and the item a
mirrored copy is of (docs/architecture/links.md#addresses).

A canonical address changes a stored one only where two spellings name one thing: a
mirrored copy's `#<source id>` suffix goes (a link names the item, never the copy), and a
web address drops its fragment and lower-cases its scheme and host. Every other address
is kept as stored, a `?` or `#` in it too, so the canonical form of an address a Loom
writer stores is that address without its mirror suffix. A canonical address is its own
canonical form, so its key is the key of every spelling of it. The key carries no
namespace, since an address names none: a link resolves to whichever namespace holds the
item.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import quote, unquote

from server.core.keyed_hash import contains_contact
from server.knowledge.domain.document_access import source_id
from server.knowledge.domain.sources import mirror_uri_suffix
from server.memory.domain.trust import fold_principal

ADDRESS_CHARS_MAX: Final = 2_048  # not a setting: the stored address bound
ENTITY_KEY_CHARS_MAX: Final = 512  # not a setting: an entity key's bound
KIND_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
ENTITY_SCHEME: Final = "entity:"
# The longest canonical entity address: the scheme, a kind of 64 characters (`KIND_RE`), `/`
# and a key of ENTITY_KEY_CHARS_MAX.
ENTITY_ADDRESS_CHARS_MAX: Final = len(ENTITY_SCHEME) + 64 + 1 + ENTITY_KEY_CHARS_MAX
PERSON_KIND: Final = "person"
DECISION_SCHEME: Final = "decision:"
# A decision's endpoint token, as the decision relations' endpoint types name it.
DECISION_END: Final = "item:decision"
# An agent's finding, a typed record (`findings.finding_address`), and its endpoint token,
# as a relation's endpoint types name a record.
RECORD_SCHEME: Final = "record:"
RECORD_END: Final = "item:record"
# A mirrored item's stored address ends with `#<its source's id>` (`sources.mirror_uri`),
# the id in its canonical lower-case form: a pattern Python's `re` and RE2 read alike.
MIRROR_SUFFIX: Final = "#[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_MIRROR_SUFFIX: Final = re.compile(MIRROR_SUFFIX + r"\Z")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
_WEB_SCHEMES: Final = frozenset({"http", "https"})
_HOST_END: Final = re.compile(r"[/?]")


@dataclass(frozen=True, slots=True)
class EntityRef:
    """An entity address's parts: `entity:<kind>/<key>`."""

    kind: str
    key: str


def canonical(address: str) -> str:
    """The canonical form of `address`, trimmed: each mirror suffix at its end stripped,
    an entity address in the form `entity_address` builds, a web address without its
    fragment and with its scheme and host lower-cased; any other address as given.
    ValueError for an empty address, one over ADDRESS_CHARS_MAX, one holding a control
    character, and an entity address `entity_address` refuses (`contact_in_clear` for a
    contact in its key). The path and query of a web address are kept byte for byte: no
    parse and rebuild, which would drop an empty `?` and re-encode. Each cut trims what
    it leaves, so the result is its own canonical form."""
    a = address.strip()
    if not a or len(a) > ADDRESS_CHARS_MAX or _CONTROL.search(a):
        raise ValueError("address_invalid")
    # every suffix at the end goes: `#<id>#<id>` would leave one that a second call strips
    while m := _MIRROR_SUFFIX.search(a):
        a = a[: m.start()].rstrip()
    if not a:
        raise ValueError("address_invalid")
    if a[: len(ENTITY_SCHEME)].lower() == ENTITY_SCHEME:
        ref = parse_entity(a)
        if ref is None:
            raise ValueError("address_invalid")
        return entity_address(ref.kind, ref.key)
    scheme, sep, rest = a.partition("://")
    if not sep or scheme.lower() not in _WEB_SCHEMES:
        return a
    rest = rest.split("#", 1)[0].rstrip()
    end = m.start() if (m := _HOST_END.search(rest)) else len(rest)
    userinfo, at, host = rest[:end].rpartition("@")
    return f"{scheme.lower()}://{userinfo}{at}{host.lower()}{rest[end:]}"


def key(org: str, address: str) -> int:
    """The 64-bit key of `address` in `org`: the first 8 bytes of
    sha256(org \\0 canonical address), big-endian; never 0. No namespace: an address
    names none."""
    digest = hashlib.sha256(f"{org}\0{canonical(address)}".encode()).digest()
    return int.from_bytes(digest[:8], "big") or 1


def entity_address(kind: str, key: str) -> str:
    """`entity:<kind>/<key>`: `kind` lower-case letters, digits and underscores starting
    with a letter, at most 64 characters; `key` trimmed, its case kept (error codes and
    versions are case-sensitive) but for a person's, which is case-folded as a principal
    is, and then 1 to ENTITY_KEY_CHARS_MAX characters, with no control character, no
    leading `/` and no mirror suffix, so the result is its own canonical form.
    ValueError("contact_in_clear") for a key holding a contact, so no entity address
    holds one in clear; ValueError("address_invalid") otherwise."""
    k = key.strip()
    if kind == PERSON_KIND:
        k = fold_principal(k)  # before the bound: folding lengthens `ß` to `ss`
    if (
        not KIND_RE.fullmatch(kind)
        or not k
        or len(k) > ENTITY_KEY_CHARS_MAX
        or k.startswith("/")
        or _CONTROL.search(k)
        or _MIRROR_SUFFIX.search(k)
    ):
        raise ValueError("address_invalid")
    if contains_contact(k):
        raise ValueError("contact_in_clear")
    return f"{ENTITY_SCHEME}{kind}/{k}"


def parse_entity(address: str) -> EntityRef | None:
    """The kind (lower-cased) and key of an entity address, split at the first `/`; None
    for any other address."""
    if address[: len(ENTITY_SCHEME)].lower() != ENTITY_SCHEME:
        return None
    kind, sep, k = address[len(ENTITY_SCHEME) :].partition("/")
    kind = kind.lower()
    return EntityRef(kind, k) if sep and KIND_RE.fullmatch(kind) else None


@dataclass(frozen=True, slots=True)
class DecisionRef:
    """A decision address's parts: `decision:<namespace>/<memory key>[/<version>]`."""

    # the namespace the decision is read under: a per-item decision's collection, never
    # its mirror, so a decision moved between the two keeps its address
    namespace: str
    memory_key: str
    # '' names the decision; else one of its versions, an opaque token stable for the
    # version's life
    version: str = ""


def scheme_address(scheme: str, parts: Sequence[str]) -> str:
    """`<scheme><part>/<part>...`, each part percent-encoded with no character kept, so
    the address has one spelling whatever its parts hold and is its own canonical form."""
    return scheme + "/".join(quote(p, safe="") for p in parts)


def scheme_parts(address: str, scheme: str, counts: Collection[int]) -> tuple[str, ...] | None:
    """The decoded parts of an address `scheme_address` writes under `scheme`, when it
    has one of `counts` parts; None for any other address and for a spelling it would not
    write (an empty part, a lower-case escape)."""
    if not address.startswith(scheme):
        return None
    raw = address[len(scheme) :].split("/")
    if len(raw) not in counts or not all(raw):
        return None
    try:
        parts = tuple(unquote(p, errors="strict") for p in raw)
    except UnicodeDecodeError:
        return None
    return parts if scheme_address(scheme, parts) == address else None


def decision_address(namespace: str, memory_key: str, version: str = "") -> str:
    """`decision:<namespace>/<memory key>[/<version>]`, each part percent-encoded
    (`scheme_address`). ValueError("address_invalid") for an empty namespace or key, and
    for an address over ADDRESS_CHARS_MAX."""
    if not namespace or not memory_key:
        raise ValueError("address_invalid")
    parts = (namespace, memory_key, version) if version else (namespace, memory_key)
    out = scheme_address(DECISION_SCHEME, parts)
    if len(out) > ADDRESS_CHARS_MAX:
        raise ValueError("address_invalid")
    return out


def parse_decision_address(address: str) -> DecisionRef | None:
    """The decision or version a decision address names; None for any other address and
    for a spelling `decision_address` would not write (an empty part, a lower-case
    escape, a length over ADDRESS_CHARS_MAX)."""
    if len(address) > ADDRESS_CHARS_MAX:
        return None
    parts = scheme_parts(address, DECISION_SCHEME, (2, 3))
    return None if parts is None else DecisionRef(*parts)


def endpoint_token(address: str) -> str:
    """An end's endpoint token for a relation check: `entity:<kind>` for an entity,
    DECISION_END for a decision, RECORD_END for an agent's finding, `item` for an item of
    unknown kind."""
    if (ref := parse_entity(address)) is not None:
        return f"entity:{ref.kind}"
    if parse_decision_address(address) is not None:
        return DECISION_END
    return RECORD_END if address.startswith(RECORD_SCHEME) else "item"


def person_address(principal: str) -> str:
    """The person entity address of a principal under any spelling (case-folded).
    ValueError("contact_in_clear") for a contact-shaped principal: it has no plain person
    address."""
    return entity_address(PERSON_KIND, principal)


def holds_contact(text: str) -> bool:
    """Whether `text` holds a contact as it stands or percent-decoded once: an address
    keeps its query byte for byte, and an email in a query value is most often encoded
    (`?attendee=ada%40example.com`)."""
    return contains_contact(text) or ("%" in text and contains_contact(unquote(text)))


def is_person_address(address: str) -> bool:
    """Whether `address` names a person under any spelling of its scheme and kind, as its
    canonical form would."""
    ref = parse_entity(address.strip())
    return ref is not None and ref.kind == PERSON_KIND


def strip_mirror(source_uri: str, tags: Sequence[str]) -> str:
    """The item a stored address names: a mirrored copy's address without the
    `#<source id>` its ownership tag names (`document_access.source_id`), any other
    address unchanged."""
    sid = source_id(source_uri, tags)
    return source_uri.removesuffix(mirror_uri_suffix(sid)) if sid else source_uri

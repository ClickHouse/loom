"""The namespaces an audit row names besides its own, and the row as a reader gets it.

An audit row is filed under one namespace and listed to that namespace's readers, and
the subject of some events names another one: a document move's rows name the namespace
at the move's other end, a declassification's row the label namespaces it dropped, a
restore's row the namespace its snapshot was taken from, and a procedure fork's row the
namespace of the original. A reader is told a name only when it reads that namespace. A
field that holds one name is blank for any other reader, as a copy's source is
(`copy_rules.unnamed_source`); a list keeps the names the reader reads, in stored order,
with the count of the others beside it, as a label settings change's does
(`label_settings_audit.scoped_label_subject`). A restore and a fork can name a namespace
of another org than the row's: no reader of the row is told that name, or that org.

The row of a sign-in, an account link, a password link or a token mint lists the
namespaces the account or the token holds, and a token's role map is keyed by them; the
row of a bot's consent lists the namespaces the consent covers, each with its role. It
is filed under `-`, or under the one namespace a token names, and can list every
namespace of the org, so a reader is told the names its read of the whole org shows
(`Naming.org_read`) in place of a viewer check of each, with the others counted.
Pure; the readers gather the names and ask which of them the caller reads
(`server/memory/app/copy_rule_audit.py`)."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

# A document move writes two rows: the op's own under the namespace the documents left,
# which names where they went, and one under the namespace they went to, which names
# where they came from.
MOVE_EVENT: Final = "knowledge.move"
# The row a confirmed declassification leaves under its target.
DECLASSIFIED_EVENT: Final = "governance.declassified"
# The row a restore leaves under its target, which names where the snapshot was taken.
RESTORE_EVENT: Final = "namespace.restore"
# The op's own row of a procedure fork, filed under the fork's namespace, which names
# the original's.
FORK_EVENT: Final = "procedure.fork"
# A claim of every namespace, which names none: it is answered to every reader.
EVERY: Final = "*"


@dataclass(frozen=True, slots=True)
class Naming:
    """Where one event's audit subject names namespaces other than the row's own."""

    # The fields that each hold one name.
    single: tuple[str, ...] = ()
    # The fields that each hold a list of names, each with the field that counts the
    # entries a reader is not told.
    lists: tuple[tuple[str, str], ...] = ()
    # The fields that each hold an object keyed by names, each with the field that counts
    # the keys a reader is not told.
    maps: tuple[tuple[str, str], ...] = ()
    # The fields that each hold a list of `[name, role]` pairs, each with the field that
    # counts the pairs a reader is not told.
    pairs: tuple[tuple[str, str], ...] = ()
    # The fields that hold a SHA-256 over the listed names, which a reader who guesses a
    # name computes too.
    hashes: tuple[str, ...] = ()
    # The field that holds the org the `single` names are of, for an event that can name
    # a namespace of another org; blank or absent there is the row's own org.
    org: str = ""
    # Whether a name is answered by what the reader's read of the whole org shows,
    # resolved once for the rows of one read, in place of a viewer check of each name.
    org_read: bool = False


# The namespaces an account or a token holds, as the rows of the accounts and the mints
# list them.
_HELD: Final = Naming(lists=(("namespaces", "namespaces_hidden"),), org_read=True)
# The namespaces a bot's consent covers, each with the role on it, as the rows of a
# consent list them.
_CONSENT: Final = Naming(pairs=(("ns_roles", "ns_roles_hidden"),), org_read=True)


# The events whose subject names other namespaces, each with where it names them. An
# event joins with one entry; a subject of any other event is answered as stored.
NAMING_EVENTS: Final[Mapping[str, Naming]] = {
    MOVE_EVENT: Naming(single=("from_namespace", "to_namespace")),
    # The value that confirmed the declassification covers the entries it dropped
    # (`declassify.preview_hash`).
    DECLASSIFIED_EVENT: Naming(lists=(("dropped", "dropped_hidden"),), hashes=("preview_sha256",)),
    # The payload a restore writes back says where it was taken, and its caller sends it.
    RESTORE_EVENT: Naming(single=("source_namespace",), org="source_org"),
    # A fork's caller read the original; a reader of the fork's namespace may not.
    FORK_EVENT: Naming(single=("from_namespace",), org="from_org"),
    # A person's accounts, as a sign-in, a link to a provider, a password link and the
    # password it set list them.
    "auth.sso_signin": _HELD,
    "auth.sso_linked": _HELD,
    "auth.password_link_made": _HELD,
    "auth.password_set": _HELD,
    # A token's claim, and for one scoped to namespaces its role on each.
    "auth.platform_admin_minted": _HELD,
    "token.minted": Naming(
        lists=_HELD.lists, maps=(("ns_roles", "ns_roles_hidden"),), org_read=True
    ),
    # A person's consent for a bot, its end, and an admin's consent for a group.
    "auth.delegation_granted": _CONSENT,
    "auth.delegation_revoked": _CONSENT,
    "auth.delegation_admin_consent_set": _CONSENT,
}


def _audit_object(subject: str) -> dict[str, Any] | None:
    """The subject as its writer stores it, a JSON object; None for any other."""
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _entries(parsed: Mapping[str, Any], field: str) -> list[Any]:
    """The entries of the list `field` holds, none for a subject without the field. A
    value that is not a list is read as its one entry."""
    if field not in parsed:
        return []
    held = parsed[field]
    return held if isinstance(held, list) else [held]


def _keys(parsed: Mapping[str, Any], field: str) -> list[Any] | None:
    """The keys of the object `field` holds; none for a subject without the field or
    with a blank one, and None for a value of any other shape, which is not answered."""
    held = parsed.get(field)
    if held is None:
        return []
    return list(held) if isinstance(held, dict) else None


def _pair_name(entry: Any) -> Any:
    """The name a `[name, role]` pair holds; None for an entry of any other shape."""
    return entry[0] if isinstance(entry, list) and len(entry) == 2 else None


def _told(name: Any, readable: Collection[str]) -> bool:
    """Whether a reader of `readable` is told the entry `name`: a name it reads, or the
    claim of every namespace (`EVERY`). An entry that is not a name is not."""
    return isinstance(name, str) and (name == EVERY or name in readable)


def _elsewhere(naming: Naming, parsed: Mapping[str, Any], org: str) -> bool:
    """Whether the `single` names of a row of `org` are another org's: the event keeps
    their org in a field (`Naming.org`), and the row holds one there that is not `org`."""
    return bool(naming.org) and parsed.get(naming.org) not in ("", None, org)


def _names(naming: Naming, parsed: Mapping[str, Any], org: str) -> set[str]:
    """The namespaces of `org` that the fields of `naming` name in `parsed`. A name of
    another org is none of them, nor is the claim of every namespace (`EVERY`)."""
    named = [] if _elsewhere(naming, parsed, org) else [parsed.get(f) for f in naming.single]
    named += [entry for field, _ in naming.lists for entry in _entries(parsed, field)]
    named += [key for field, _ in naming.maps for key in _keys(parsed, field) or ()]
    named += [_pair_name(pair) for field, _ in naming.pairs for pair in _entries(parsed, field)]
    return {name for name in named if isinstance(name, str) and name and name != EVERY}


def other_namespaces(event: str, subject: str, org: str) -> set[str]:
    """The namespaces of `org`, the row's own, that the audit subject of `event` names
    and a viewer check answers for, one by one: none for an event outside
    `NAMING_EVENTS`, and none for one whose names the reader's read of the whole org
    answers (`held_namespaces`). A name of another org is none of them: no check of
    `org` answers for it."""
    naming = NAMING_EVENTS.get(event)
    if naming is None or naming.org_read:
        return set()
    return _names(naming, _audit_object(subject) or {}, org)


def held_namespaces(event: str, subject: str, org: str) -> set[str]:
    """The namespaces of `org` that the audit subject of `event` lists as held by an
    account, a token or a consent, which the reader's read of the whole org answers for
    (`Naming.org_read`); none for any other event."""
    naming = NAMING_EVENTS.get(event)
    if naming is None or not naming.org_read:
        return set()
    return _names(naming, _audit_object(subject) or {}, org)


def scoped_naming_subject(event: str, subject: str, readable: Collection[str], org: str) -> str:
    """The audit subject of `event`, one of `NAMING_EVENTS`, on a row of `org`, for a
    reader who reads `readable` there: as stored, byte for byte, when it names no other
    namespace. Otherwise a field that holds one name is blank, and a list keeps the names
    in `readable`, in stored order, with the count of the entries left out in the field
    beside it, as an object keyed by names keeps the keys in `readable`, and a list of
    `[name, role]` pairs the pairs whose name is in `readable`, each counting the
    others. A claim of every namespace (`EVERY`) is kept: it names none. A name of
    another org than `org` is blank for every reader, and so is the field that names that
    org (`Naming.org`): `readable` holds namespaces of `org` alone. A hash over the names
    is then answered as its length alone, the form an op's audit subject keeps a field
    named for a SHA-256 in (`audit.names_a_hash`). Every other field is as stored. An
    entry that is not a name is left out and counted, an object of another shape is
    answered empty and counted as one, and a subject that is not a JSON object is
    withheld whole."""
    naming = NAMING_EVENTS[event]
    parsed = _audit_object(subject)
    if parsed is None:
        return "{}"
    cut: dict[str, Any] = {}
    elsewhere = _elsewhere(naming, parsed, org)
    if elsewhere:
        cut[naming.org] = ""
    for field in naming.single:
        name = parsed.get(field)
        if name in ("", None):
            continue
        if elsewhere or not _told(name, readable):
            cut[field] = ""
    for field, count in naming.lists:
        entries = _entries(parsed, field)
        kept = [name for name in entries if _told(name, readable)]
        if len(kept) != len(entries):
            cut |= {field: kept, count: len(entries) - len(kept)}
    for field, count in naming.pairs:
        entries = _entries(parsed, field)
        kept = [pair for pair in entries if _told(_pair_name(pair), readable)]
        if len(kept) != len(entries):
            cut |= {field: kept, count: len(entries) - len(kept)}
    for field, count in naming.maps:
        keys = _keys(parsed, field)
        if keys is None:
            # Not the object its writer stores: nothing of it is answered.
            cut |= {field: {}, count: 1}
            continue
        held = [key for key in keys if _told(key, readable)]
        if len(held) != len(keys):
            cut |= {field: {key: parsed[field][key] for key in held}, count: len(keys) - len(held)}
    if not cut:
        return subject
    for field in naming.hashes:
        if covered := parsed.get(field):
            # A value that is not text is no hash the writer stores: it keeps no length.
            cut[field] = {"chars": len(covered) if isinstance(covered, str) else 0}
    return json.dumps(parsed | cut, sort_keys=True)

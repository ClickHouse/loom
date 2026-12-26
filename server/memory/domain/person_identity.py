"""Person identities of turn-map participants
(docs/architecture/entity-identity.md#person-identities).

A participant's identity is the sorted person keys (`keyed_hash.person_key`) of its own
identifiers: its verified email, and the contact keys of the person record its own
upstream account id names in the writing source's identity stream. It is held in its
map's participant list and, as the union over the list, in the row's `person_keys`
column. A key is drawn from the email's person hash (`person_hash(org, "email", e)`), the
form a stored speaker scope holds, so a scope's email hashes and a clear email give one
key. A reader is served one person address per identity (`anchor`): the oldest of the
person records it can read that hold the identity's keys.

Pure: no I/O. `email_key` and `email_keys` hash, so their caller loads the entity hash
key first (`server.memory.app.entity_key.ensure`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core import keyed_hash
from server.erasure.domain.person_hash import person_hash

# schemas/migrations/395_person_identities.sql: no participant's identity is written
# until every live replica runs it, and so finds the participants that hold the person's
# keys in a speaker preview. A preview finds such a participant by its own upstream id
# (`speaker_matches.IDENTIFIED_IDS`: a Slack item's member id, or a store id of an author
# id kind, `discussion.UID_KINDS`), so a writer stamps another participant's keys only
# when they come from its own email, which it also stores and an erasure matches it by.
PERSON_IDENTITY_MIGRATION: Final = 395
# not a setting: the keys one identity holds; a record's keys past it are cut and counted
PERSON_KEYS_MAX: Final = 16
# not a setting: the identities one identification or address read takes; its callers batch
IDENTITIES_MAX: Final = 500
# not a setting: the person records one identity's address is chosen among; past it the
# identity is shared and served no address
HOLDERS_MAX: Final = 64


@dataclass(frozen=True, slots=True)
class ParticipantRef:
    """One participant as identification reads it: its own identifiers, never its name."""

    email: str = ""  # lower-cased; '' when none
    # The composer's word that the upstream attests the address (a confirmed member
    # directory email, an account the store authenticated), never what a profile, a file
    # or a header claims.
    email_verified: bool = False
    store_id: str = ""  # the upstream account id; '' when none
    # Whether `store_id` may link the participant to a person record: an upstream author
    # id (`Participant.upstream_id`), by which the speaker erasure matches the
    # participant, so every key it links goes with the participant.
    linkable: bool = False


@dataclass(frozen=True, slots=True)
class IdentityScope:
    """Where a participant's store id means an account: the writing source's identity
    stream, whose records live in the source's registration namespace, a mirrored
    source's too."""

    namespace: str
    # The origin the stream writes its records as (`identity_stream.origin`).
    origin: str


@dataclass(frozen=True, slots=True)
class PersonIdentity:
    keys: tuple[str, ...] = ()  # sorted person keys; () leaves the quoted name unresolved
    basis: frozenset[str] = frozenset()  # email, upstream_id: for counters, never stored


@dataclass(frozen=True, slots=True)
class Holder:
    """A served person record that holds one of an identity's keys, as the address read
    sees it."""

    address: str  # entity:<kind>/<key>
    namespace: str
    kind: str
    origin: str
    first_seen: datetime  # kept through refreshes and takeovers, so the anchor is stable
    person_keys: tuple[str, ...]


def anchor(candidates: Sequence[Holder], kept: Mapping[str, str]) -> Holder | None:
    """The record an identity's address names: among `candidates`, less each whose
    address `kept` maps to another candidate's (the other end of a `same` decision in
    force maps to its kept end), the one first seen earliest, then by address. None for
    no candidate; every candidate when the decisions leave none."""
    held = {c.address for c in candidates}
    pool = [c for c in candidates if kept.get(c.address) not in held] or candidates
    return min(pool, key=lambda c: (c.first_seen, c.address), default=None)


def identity_keys(own: Sequence[str], linked: Sequence[str]) -> tuple[tuple[str, ...], bool]:
    """A participant's keys: its own email's, then those its store id links, each once,
    the first PERSON_KEYS_MAX of them, sorted; and whether any were cut."""
    ordered = list(dict.fromkeys([*own, *linked]))
    return tuple(sorted(ordered[:PERSON_KEYS_MAX])), len(ordered) > PERSON_KEYS_MAX


def email_key(org: str, email: str) -> str | None:
    """The person key of `email` as a participant holds it; None for a blank email.
    EntityKeyUnavailable for any other email before the entity hash key is loaded."""
    try:
        email_hash = person_hash(org, "email", email)
    except ValueError:
        return None
    return keyed_hash.person_key(email_hash)


def email_keys(org: str, emails: Iterable[str]) -> tuple[str, ...]:
    """The person keys of `emails` (`email_key`), sorted and distinct; a blank email is
    skipped."""
    return tuple(sorted({k for e in emails if (k := email_key(org, e)) is not None}))


__all__ = [
    "HOLDERS_MAX",
    "IDENTITIES_MAX",
    "PERSON_IDENTITY_MIGRATION",
    "PERSON_KEYS_MAX",
    "Holder",
    "IdentityScope",
    "ParticipantRef",
    "PersonIdentity",
    "anchor",
    "email_key",
    "email_keys",
    "identity_keys",
]

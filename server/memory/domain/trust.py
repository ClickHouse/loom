"""Verification state of a memory row — derived, never stored.

A row carries at most one attestation: `verified_by` (an actor string),
`verified_at`, and `verified_sha256` (the canonical content hash the actor
attested to). The attestation binds to CONTENT, so the state has to be
derived at read time against the row's current hash:

  human    — attested by a person and the content has not changed since
  process  — attested by a service account (CI, a validator) and unchanged
  stale    — attested, but the content changed after the attestation (or the
             current hash cannot be established, which is treated the same
             way: an attestation that cannot be confirmed confers nothing)
  none     — never attested

Actor strings follow `<kind>:<subject>`. The kind is decided from the caller's
token at verify time, never taken from the caller's input under auth, so an
agent cannot promote its own write to `human:`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from server.core.hashing import hash_text, sha256_value_json
from server.core.principals import HUMAN_PREFIX, PLATFORM, PROCESS_PREFIX, USER
from server.memory.domain.provenance import is_pipeline_actor

VerificationState = Literal["human", "process", "stale", "none"]
# The states in which an attestation binds the row's current content.
CONFIRMED_STATES: frozenset[VerificationState] = frozenset({"human", "process"})

# The kinds of principal that stand for a user, as `label_actors` lists them: a person,
# an end user (`human:user:<id>`) and a service account; a pattern ClickHouse and
# Postgres both read.
PRINCIPAL_KINDS = f"^({HUMAN_PREFIX}({USER})?|{PROCESS_PREFIX})"
# The principal a memory row's actor names, as the `actor_subject_bloom` index holds it:
# the migration's expression, byte for byte (tests/unit/test_proven_query_migration.py).
ACTOR_SUBJECT = f"lowerUTF8(replaceRegexpOne(actor, '{PRINCIPAL_KINDS}', ''))"
_PRINCIPAL_KIND = re.compile(PRINCIPAL_KINDS)

# An operator in an org other than its own is `platform:<subject>` there
# (`principals.actor_in`).
_ACTOR_RE = re.compile(r"^(human|process|platform):\S+$")

# A row with no content hash carries the column DEFAULT.
_UNSET_HASHES = frozenset({"", "0"})


def folded_names(param: str) -> str:
    """The names bound as `param` (`Array(String)`, lowered in Python) as ClickHouse SQL,
    each folded with `lowerUTF8`: what a term compares a value folded with `lowerUTF8` with.
    `str.lower()` keeps some capitals `lowerUTF8` lowers (U+A7DC), so a stored name holding
    one would fold away from the name Python bound; folded on both sides, the two agree
    wherever `lowerUTF8` lowers what Python lowers."""
    return f"arrayMap(u -> lowerUTF8(u), {{{param}:Array(String)}})"


def spelled(value: str, param: str = "spellings") -> str:
    """A ClickHouse condition that `value` (SQL text) is one of the names bound as `param`,
    both folded with `lowerUTF8` (`folded_names`). `has` with the folded list on the left, which
    a bloom index on `lowerUTF8(value)` serves."""
    return f"has({folded_names(param)}, lowerUTF8({value}))"


def names_user(column: str) -> str:
    """A ClickHouse condition that principal column `column` (`kind:subject`) names the
    user under one of their spellings (`{spellings:Array(String)}`, lower-cased): its
    subject without its kind, folded as `ACTOR_SUBJECT` reads `actor` (`spelled`)."""
    return spelled(f"replaceRegexpOne({column}, '{PRINCIPAL_KINDS}', '')")


def is_valid_actor(actor: str) -> bool:
    return bool(_ACTOR_RE.match(actor or ""))


def fold_principal(actor: str) -> str:
    """A usage label's principal as it is stamped and matched: case-folded, since a
    subject is one principal in any case. `str.casefold` has no context rule, unlike
    `str.lower` (a capital sigma lowers to `ς` at a word's end), so folding a prefixed
    principal and prefixing a folded spelling give the same string. It is the standard
    caseless match, so it also folds `ß` to `ss`, `ſ` to `s` and `ﬁ` to `fi`: names equal
    under Unicode case folding (`straße@example.test`, `strasse@example.test`) are one
    principal for usage labels, and their labels are retracted and erased together."""
    return actor.casefold()


def subject_of(actor: str) -> str:
    """The principal an actor string (`principals.actor_for`) names: its subject; '' for an
    actor of neither kind, an operator's (`platform:<subject>`, which names no member of the
    org) included, and for a pipeline's own actor (`provenance.is_pipeline_actor`), which no
    principal stands behind."""
    if is_pipeline_actor(actor):
        return ""
    for prefix in (HUMAN_PREFIX, PROCESS_PREFIX):
        if actor.startswith(prefix):
            return actor[len(prefix) :]
    return ""


def principal_subject(principal: str) -> str:
    """The principal `principal` (`kind:subject`) without its kind (`PRINCIPAL_KINDS`), in
    its own case."""
    return _PRINCIPAL_KIND.sub("", principal, count=1)


def actor_subject(actor: str) -> str:
    """The principal `ACTOR_SUBJECT` reads from a memory row's `actor`, as a user erasure
    matches the row's writer: `principal_subject`, lower-cased."""
    return principal_subject(actor).lower()


def author_of(actor: str) -> str:
    """The principal behind `actor` as a reviewer or a read receipt names it: its subject
    (`subject_of`), or an operator's actor whole, which is the operator's own spelling in
    another org (`principals.subject_in`)."""
    return actor if actor.startswith(PLATFORM) else subject_of(actor)


def hash_is_set(sha: str | None) -> bool:
    return (sha or "") not in _UNSET_HASHES


def attests(
    verified_by: str | None, verified_sha256: str | None, current_sha256: str | None
) -> bool:
    """Whether the row counts as verified: its attestation binds its current
    content (`verification_state` is human or process). A row with an
    actor and no attested hash does not: memory.verify, the only writer of an
    attestation, always writes the hash with the actor, so an empty one binds
    nothing. The SQL form is `memory_repo.sql.attested_sql`."""
    return verification_state(verified_by, verified_sha256, current_sha256) in CONFIRMED_STATES


def confirmed(pinned: bool, state: str) -> bool:
    """Whether a person or a service account stood behind the row: it is pinned, or its
    attestation binds its current content (`state` from `verification_state`)."""
    return pinned or state in CONFIRMED_STATES


def verification_state(
    verified_by: str | None,
    verified_sha256: str | None,
    current_sha256: str | None,
) -> VerificationState:
    """Derive the state from the three attestation columns and the row's current hash."""
    if not verified_by:
        return "none"
    if (
        hash_is_set(verified_sha256)
        and hash_is_set(current_sha256)
        and verified_sha256 == current_sha256
    ):
        return "human" if verified_by.startswith(HUMAN_PREFIX) else "process"
    return "stale"


# ClickHouse form of the `stale` state, over the unaliased columns of `loom.memory`: an
# actor, and an attested hash that does not bind the row's stored content hash. For a
# row with an actor it holds exactly where `memory.store.sql.attested_sql` does not. A
# row whose stored hash is unset is stale here, though a single-row read confirms it by
# hashing the value (`live_sha256`): every attestation `memory.verify` writes stores the
# hash.
STALE_SQL = (
    "verified_by != '' AND (verified_sha256 = '' OR content_sha256 IN ('', '0')"
    " OR verified_sha256 != content_sha256)"
)


def row_verification(r: Mapping[str, Any]) -> VerificationState:
    """Verification state of a selected row."""
    current = selected_row_sha256(r)
    return verification_state(r.get("verified_by") or "", r.get("verified_sha256") or "", current)


def selected_row_sha256(r: Mapping[str, Any]) -> str:
    """A selected row's live hash (`live_sha256`); `value` is the stored JSON text, so it is
    hashed as selected."""
    whole = r.get("value") is not None and not r.get("value_truncated")
    return live_sha256(r.get("content_sha256"), str(r["value"]) if whole else None)


def row_content_sha256(row: Any) -> str:
    """A MemoryRow's live hash (`live_sha256`); its `value` is decoded, so it is re-encoded
    to hash a row whose column is unset, and only such a row."""
    stored = getattr(row, "content_sha256", None)
    text = hash_text(stored)
    if hash_is_set(text):
        return text
    value = getattr(row, "value", None)
    whole = value is not None and not getattr(row, "value_truncated", False)
    return sha256_value_json(json.dumps(value, default=str)) if whole else ""


def live_sha256(stored: str | bytes | None, value_json: str | None) -> str:
    """The row's live content hash: the stored column when set, else the hash of the value's
    JSON text when it was read whole (None when missing or cut), else '' (cannot be
    confirmed)."""
    column = hash_text(stored)
    if hash_is_set(column):
        return column
    return "" if value_json is None else sha256_value_json(value_json)

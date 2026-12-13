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

from server.core.hashing import (
    _no_repeated_key,
    hash_text,
    native_rendered_value,
    served_content_sha256,
    sha256_value_json,
)
from server.memory.domain.provenance import is_pipeline_actor

VerificationState = Literal["human", "process", "stale", "none"]
# The states in which an attestation binds the row's current content.
CONFIRMED_STATES: frozenset[VerificationState] = frozenset({"human", "process"})

HUMAN_PREFIX = "human:"
PROCESS_PREFIX = "process:"

_ACTOR_RE = re.compile(r"^(human|process):\S+$")

# A row with no content hash carries the column DEFAULT.
_UNSET_HASHES = frozenset({"", "0"})


def is_valid_actor(actor: str) -> bool:
    return bool(_ACTOR_RE.match(actor or ""))


def actor_for(subject: str, *, is_service_account: bool) -> str:
    """Actor string for a verifying caller: kind from the token, never the body."""
    return f"{PROCESS_PREFIX if is_service_account else HUMAN_PREFIX}{subject}"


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
    """The principal an actor string (`actor_for`) names: its subject; '' for one of
    neither kind, and for a pipeline's own actor (`provenance.is_pipeline_actor`),
    which no principal stands behind."""
    if is_pipeline_actor(actor):
        return ""
    for prefix in (HUMAN_PREFIX, PROCESS_PREFIX):
        if actor.startswith(prefix):
            return actor[len(prefix) :]
    return ""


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


def content_hash_mode() -> str:
    """Which canonical content hash reads, verify preconditions, attestations and
    verification states bind. `projection` hashes the value as the previous build's reads
    rendered it (the transition mode that keeps N-1 and N tokens interchangeable while a
    fleet upgrades); `complete` hashes the full persisted value (flip to once every node
    runs the new build). Read at call time so tests can switch it on the singleton."""
    from server.settings import settings

    return str(settings.memory_content_hash_mode)


def content_sha256_of(value: Any) -> str:
    """The canonical content hash of a decoded memory value under the current mode: the
    full value under `complete`; under `projection`, the hash the previous build's
    `SERVED_VALUE` served — the native-rendered object when its rendering is longer than
    `{}`, else the full value (the previous build's text fallback for a rendering that
    short). Prefer `row_content_hash` for a row that carries `value_json`, whose
    rendering is the exact text the previous build served. The decoded-value model
    reproduces the member dropping only: ClickHouse also nests dotted keys and
    normalizes numbers and escapes in the JSON column, so for such values this helper
    and the row's token can differ — hash the row when one is available."""
    if content_hash_mode() == "complete":
        return served_content_sha256(value)
    rendered = native_rendered_value(value)
    if len(json.dumps(rendered, default=str)) > 2:
        return served_content_sha256(rendered)
    return served_content_sha256(value)


def _row_field(row: Any, name: str) -> Any:
    """One field of a row: a mapping (raw SQL row) or a MemoryRow attribute."""
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _parse_served(raw: str) -> Any:
    """The parse `_hydrate` applies to the served text (`parse_memory_value`): decoded
    JSON, else the raw text."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError, TypeError):
        return raw


def _is_object_text(text: str) -> bool:
    """Whether `SERVED_VALUE`'s first branch takes the text: valid JSON starting with
    `{` after whitespace, as ClickHouse's `isValidJSON` accepts it — a repeated key is
    not valid, where `json.loads` alone would keep the last one."""
    if not text.lstrip().startswith("{"):
        return False
    try:
        json.loads(text, object_pairs_hook=_no_repeated_key)
    except (ValueError, RecursionError):
        return False
    return True


def _served_object(row: Mapping[str, Any]) -> Any:
    """The value the row serves, parsed as a read hydrates it: the stored `value` text
    when it is a valid JSON object (null and empty members, whole floats and as-written
    strings preserved), else the `value_json` rendering when it is longer than `{}`,
    else the `value` text — the decision `SERVED_VALUE` of `memory.store.sql` makes for
    the row's columns. A listing hashes a raw mapping and a point read hashes the
    `MemoryRow` it hydrates from the same text, so both compute the same object."""
    text = str(row.get("value") or "")
    if _is_object_text(text):
        return _parse_served(text)
    rendering = str(row.get("value_json") or "")
    if len(rendering) > 2:
        return _parse_served(rendering)
    return _parse_served(text)


def _row_value(row: Any) -> Any:
    """A row's full decoded served value: `_served_object` for a raw mapping, the
    `value` a MemoryRow was hydrated with — the same `SERVED_VALUE` text parsed, so
    both branches hash one object."""
    if isinstance(row, Mapping):
        return _served_object(row)
    return getattr(row, "value", None)


def row_content_hash(row: Any) -> str:
    """The canonical hash of the value a row serves under the current mode — the one a read
    token, verify's precondition and an attestation must agree on. `complete` hashes the
    value the row serves (its `SERVED_VALUE` text parsed, the object a point read
    hashes); `projection` hashes the row's `value_json`
    column — the exact
    text the previous build's `SERVED_VALUE` served (the `len > 2` rule
    reproduces its text fallback for scalar rows, so those hash their raw text in both
    builds)."""
    if content_hash_mode() == "complete":
        return served_content_sha256(_row_value(row))
    raw = _row_field(row, "value_json")
    if isinstance(raw, dict):
        raw = json.dumps(raw, sort_keys=True, separators=(",", ":"))
    if raw and len(str(raw)) > 2:
        try:
            native = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, ValueError, TypeError):
            native = None
        if native is not None:
            return served_content_sha256(native)
    return served_content_sha256(_row_value(row))


def row_content_sha256(row: Any) -> str:
    """A MemoryRow's live hash (`live_sha256`); its `value` is decoded, so it is re-encoded
    to hash a row whose column is unset, and only such a row. Under the projection mode
    the re-encoding hashes the previous build's rendering, so the hash an attestation
    wrote keeps binding the row."""
    stored = getattr(row, "content_sha256", None)
    text = hash_text(stored)
    if hash_is_set(text):
        return text
    value = getattr(row, "value", None)
    whole = value is not None and not getattr(row, "value_truncated", False)
    return row_content_hash(row) if whole else ""


def live_sha256(stored: str | bytes | None, value_json: str | None) -> str:
    """The row's live content hash: the stored column when set, else the hash of the value's
    JSON text when it was read whole (None when missing or cut), else '' (cannot be
    confirmed). Under the projection mode the text is re-rendered as the previous build
    served it, so its hash matches the tokens that build issued."""
    column = hash_text(stored)
    if hash_is_set(column):
        return column
    if value_json is None:
        return ""
    if content_hash_mode() == "projection":
        try:
            rendered = native_rendered_value(json.loads(value_json))
            text = json.dumps(rendered, default=str)
            if len(text) > 2:
                return sha256_value_json(text)
            return sha256_value_json(value_json)
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
    return sha256_value_json(value_json)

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
from decimal import Decimal
from typing import Any, Literal

from server.core import pg
from server.core.hashing import (
    _dotted_paths_collide,
    _no_repeated_key,
    hash_text,
    served_content_sha256,
    sha256_value,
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
    """A selected row's live hash: the stored column when set, else the hash of the value
    the row serves — the full served value for a Postgres head, which keeps the stored
    text in both columns (the token its reads bind), else the value's JSON text as
    selected."""
    whole = r.get("value") is not None and not r.get("value_truncated")
    if not whole:
        return live_sha256(r.get("content_sha256"), None)
    column = hash_text(r.get("content_sha256"))
    if hash_is_set(column):
        return column
    if _keeps_text_in_both_columns(r):
        return served_content_sha256(_served_object(r))
    return live_sha256(None, str(r["value"]))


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
    full value under `complete`; under `projection`, the hash of the full cast rendering
    (`_projection_rendering`) when it is longer than `{}`, else the full value — the
    previous build's text fallback for a rendering that short. A value that is not an
    object (a top-level array or scalar) hashes as the row that serves it does: the full
    value, the previous build's raw-text fallback for such rows. The modeled cast
    reproduces what the JSON column renders for the same text (dotted keys nest, whole
    floats become integers, escapes expand), so this helper and `row_content_hash` bind
    the same token for a value a row was written with: a fresh write records under the
    hash its committed row will serve. Prefer `row_content_hash` for a stored row,
    whose served value this hashes from the same model."""
    if content_hash_mode() == "complete":
        return served_content_sha256(value)
    if not isinstance(value, dict):
        return served_content_sha256(value)
    rendered = _projection_rendering(value)
    if len(json.dumps(rendered, default=str)) > 2:
        return served_content_sha256(rendered)
    return served_content_sha256(value)


def canonical_content_sha256(value: Any) -> str:
    """The token a write records for `value`: the hash the committed row binds on every
    surface. A Postgres head keeps the writer's serialization in both columns, so it
    binds the full served value; a ClickHouse write row binds the mode's canonical hash
    (`content_sha256_of`) — the projection rendering under `projection`, the full value
    under `complete`. The committed row serves the same token on every surface, so its
    stored column and `memory.get` agree with what the write recorded."""
    if pg.enabled():
        return served_content_sha256(value)
    return content_sha256_of(value)


def same_content_as_stored(value: Any, stored_sha: str) -> bool:
    """Whether `value` is the content a row's stored `content_sha256` column binds.
    Rows written before the projection switch hold the full-value token; rows written
    since hold the canonical token (`canonical_content_sha256`) — either match binds the
    same content, so a value-vs-stored comparison keeps its verdict for both
    populations."""
    if not stored_sha:
        return False
    return sha256_value(value) == stored_sha or canonical_content_sha256(value) == stored_sha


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
    """Whether `SERVED_VALUE`'s first branch takes the text: a text that starts with `{`
    after whitespace and casts to the JSON type, mirroring the SQL's
    `accurateCastOrNull(text, 'JSON') IS NOT NULL` object check. A strictly repeated key
    and a dotted path named twice fail the cast (the JSON type refuses a duplicated
    path), where `json.loads` alone would keep the last, so `_no_repeated_key` and
    `_dotted_paths_collide` reject the same texts here. One boundary text escapes the
    model: a repeated key whose occurrences share no path (a scalar beside a subobject
    with distinct leaves, `{"a":1,"a":{"b":2}}`) casts verbatim, so `_served_object`
    serves the `value_json` rendering instead; an app writer cannot emit such a text
    (its dict values serialize without duplicates), and for the order whose last
    occurrence is the object the rendering's parse is the cast's, so the hashed value
    still matches the previous build's."""
    if not text.lstrip().startswith("{"):
        return False
    try:
        parsed = json.loads(text, object_pairs_hook=_no_repeated_key)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and not _dotted_paths_collide(parsed)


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


_ESCAPE_RE = re.compile(r"(?<!\\)\\u([0-9a-fA-F]{4})")


def _expand_escapes(text: str) -> str:
    """A string as the JSON type renders it: a `\\uXXXX` escape the JSON parse left as
    literal characters (one the text itself doubled, `\\\\uXXXX` in the stored JSON) is
    expanded to its code point, once. The cast decodes it inside the string value; the
    Python `json.loads` of the stored text keeps the characters, so the model must too."""
    return _ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)


def _projection_rendering(value: Any, as_float: bool = False) -> Any:
    """A decoded value as the ClickHouse JSON column casts it — the rendering the previous
    build's `SERVED_VALUE` served from a row's `value_json`. The cast drops a null member
    and an empty object, nests a dotted key at its path, merges the dotted and nested
    paths of one prefix (the object a parse keeps wins over a scalar at the same path),
    renders a whole float as the integer the column reads it back as, rounds an integer
    beside a float in one array through the double, expands escapes, and keeps strings
    as written; array elements (including nulls and empty arrays) are kept.
    `row_content_hash` models it from the served value itself because the column is only
    the cast of the text a row was written with: a row stored by a build with other
    settings (date inference on, for one) holds a column that re-spells the text, so the
    column would hash a value the row does not serve. This rendering is idempotent, so
    for a row whose column the same settings cast, the model and the column agree."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            rendered = _projection_rendering(item)
            if rendered is None or (isinstance(rendered, dict) and not rendered):
                continue
            if "." in key:
                parts = key.split(".")
                cursor = out
                for part in parts[:-1]:
                    nxt = cursor.get(part)
                    if not isinstance(nxt, dict):
                        nxt = {}
                        cursor[part] = nxt
                    cursor = nxt
                _assign_projected(cursor, parts[-1], rendered)
            else:
                _assign_projected(out, key, rendered)
        return out
    if isinstance(value, list):
        unify = as_float or _unifies_to_float(value)
        items = [_projection_rendering(item, unify) for item in value]
        if unify:
            items = [
                int(float(item)) if isinstance(item, int) and not isinstance(item, bool) else item
                for item in items
            ]
        return items
    if isinstance(value, float) and value.is_integer():
        if abs(value) < 1e21:
            return int(Decimal(repr(value)))
        return value
    if isinstance(value, str):
        return _expand_escapes(value)
    return value


def _assign_projected(out: dict[str, Any], key: str, rendered: Any) -> None:
    """Place a rendered member onto `out[key]` as the cast does. Two members of one
    prefix (a dotted key and a nested object) both cast onto the same path, so a rendered
    object merges with one already there; the object the cast renders last is the one a
    parse keeps, so an object already in place wins over a later scalar, while a scalar
    already in place is replaced by the object that follows it."""
    existing = out.get(key)
    if isinstance(existing, dict):
        if isinstance(rendered, dict):
            out[key] = _merge_objects(existing, rendered)
    else:
        out[key] = rendered


def _merge_objects(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Two objects the JSON type casts onto one path, merged as the cast does: the members
    of each, a member whose value is an object in both merged recursively, and an object
    member kept over a scalar the same path holds (the rendering places the object last,
    which a parse keeps)."""
    merged = dict(first)
    for key, item in second.items():
        existing = merged.get(key)
        if isinstance(item, dict) and isinstance(existing, dict):
            merged[key] = _merge_objects(existing, item)
        elif isinstance(existing, dict):
            continue
        else:
            merged[key] = item
    return merged


def _unifies_to_float(items: list[Any]) -> bool:
    """Whether the JSON type stores `items` as one array whose number members are Float64.
    The cast keeps a member's own type, so only arrays unify: every element a number with
    a float among them, or every element an array whose element types unify to Float64.
    An integer directly beside a float thus reads back as the double's value
    (`[9007199254740993, 0.5]` renders `9007199254740992`), and so does one in an array
    of arrays (`[[9007199254740993], [0.5]]`), while an integer in a nested array beside
    a float outside it, or beside an object member, keeps its own type."""
    if all(isinstance(item, bool) or isinstance(item, (int, float)) for item in items):
        return any(isinstance(item, float) and not isinstance(item, bool) for item in items)
    if all(isinstance(item, list) for item in items):
        kinds = {_array_number_kind(item) for item in items}
        return "float" in kinds and "mixed" not in kinds
    return False


def _array_number_kind(items: list[Any]) -> str:
    """The number type one array's elements unify to: `float` when a float is among them,
    `uint64` for integers, `mixed` when kinds differ (a string, an object, a number
    beside a list)."""
    if all(isinstance(item, bool) or isinstance(item, (int, float)) for item in items):
        return (
            "float"
            if any(isinstance(item, float) and not isinstance(item, bool) for item in items)
            else "uint64"
        )
    if all(isinstance(item, list) for item in items):
        kinds = {_array_number_kind(item) for item in items}
        if "mixed" in kinds:
            return "mixed"
        return "float" if "float" in kinds else "uint64"
    return "mixed"


def _keeps_text_in_both_columns(row: Any) -> bool:
    """Whether the row is a Postgres head, which keeps the stored text in both the
    `value` and `value_json` columns (there is no JSON column rendering to serve):
    `value_json` equals `value_text` where the projection aliases the stored text, the
    `value` otherwise. A ClickHouse row whose rendering equals its text (a simple object,
    one without a null or empty member, a dotted key or a whole float) also matches; both
    branches hash the same value for it then, so the classification never changes its
    token — it only decides between the rendering and the full value for a row that has
    one."""
    if isinstance(row, Mapping):
        value_json = str(row.get("value_json") or "")
        text = str(row.get("value_text") or row.get("value") or "")
    else:
        value_json = str(getattr(row, "value_json", None) or "")
        text = str(getattr(row, "value_text", None) or "")
    return value_json == text


def row_content_hash(row: Any) -> str:
    """The canonical hash of the value a row serves under the current mode — the one a read
    token, verify's precondition and an attestation must agree on. `complete` hashes the
    value the row serves (its `SERVED_VALUE` text parsed, the object a point read
    hashes); `projection` hashes the full cast rendering of that served value — the exact
    text the previous build's `SERVED_VALUE` served, modeled from the value rather than
    the row's `value_json` column, which a row stored with other settings re-spells. A
    Postgres head keeps the stored text in both columns, so its projection token is the
    full served value, never the rendering — the token its listing, point read, verify
    and promote bind. A ClickHouse write row also keeps the caller's serialization in
    both; its projection token is the rendering its committed form will serve, so both
    records bind the same token. A row whose served value is not an object (a top-level
    array or scalar) hashes the full served value, the previous build's raw-text fallback
    for such rows. When the rendering is not longer than `{}` the full served value is
    hashed instead, the previous build's text fallback (a scalar row's hash is then its
    raw text in both builds)."""
    served = _row_value(row)
    if content_hash_mode() == "complete":
        return served_content_sha256(served)
    if not isinstance(served, dict):
        return served_content_sha256(served)
    if _keeps_text_in_both_columns(row):
        # A Postgres head keeps the stored text in both columns and serves it whole, so
        # its projection token is the full served value. A ClickHouse write row carries
        # the caller's serialization in both and will serve the cast rendering, so its
        # token is that rendering — which authority is live decides which the shape means.
        if pg.enabled():
            return served_content_sha256(served)
        return content_sha256_of(served)
    rendered = _projection_rendering(served)
    if rendered is None:
        return served_content_sha256(served)
    text = json.dumps(rendered, default=str)
    if len(text) > 2:
        return sha256_value_json(text)
    return served_content_sha256(served)


def served_value_sha256(row: Any) -> str:
    """The canonical hash of the value the row serves itself — its served text parsed — in
    both modes, for a row whose `value` column is the full stored text (a Postgres head,
    which keeps the text in both columns). The previous build hashed that full value on
    Postgres (there is no JSON column rendering to serve), so under `projection` this is
    the Postgres read token; under `complete` it equals `row_content_hash`, which hashes
    the same served value."""
    return served_content_sha256(_served_object(row))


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
    confirmed). Under the projection mode an object text is re-rendered as the previous
    build served it (the same `_projection_rendering` model `row_content_hash` hashes),
    so its hash matches the tokens that build issued; a non-object text (a top-level
    array or scalar) hashes as its raw text, which that build served verbatim."""
    column = hash_text(stored)
    if hash_is_set(column):
        return column
    if value_json is None:
        return ""
    if content_hash_mode() == "projection":
        try:
            parsed = json.loads(value_json)
        except (json.JSONDecodeError, ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            rendered = _projection_rendering(parsed)
            if rendered is not None:
                text = json.dumps(rendered, default=str)
                if len(text) > 2:
                    return sha256_value_json(text)
        return sha256_value_json(value_json)
    return sha256_value_json(value_json)

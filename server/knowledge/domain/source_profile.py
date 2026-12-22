"""Source profiles (docs/architecture/links.md#profiles-and-trust): what a source's
items state beyond their text. Field rules turn stored metadata fields into declared
links, `link_edges` writes the links absolute URLs in the text state, `person_edges`
lets field rules name people, and `trust` names the origins whose links are strong.

A profile is stored as rows of the source's rules table under the kinds
`PROFILE_RULE_KINDS` reserves (docs/architecture/source-governance.md#profile-rows): one
`profile` row (`PROFILE_ROW_ID`) holding the switches and field rules, and one `trust`
row per entry. A build reads and writes only the kinds it runs (`RUN_KINDS`): a row of
another kind, and a key of the `profile` row it does not know, are a later build's, kept
as stored. Pure: no I/O."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from server.core.hashing import sha256_text, sha256_value
from server.core.input_bounds import ClosedModel
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import RelationName

# Never joins source_rules.RULE_KINDS: a rule of that list deletes the items it matches
# for good, a profile rule changes only what is derived from them.
PROFILE_RULE_KINDS: Final = (
    "reference",
    "facet",
    "machine_block",
    "boilerplate",
    "trust",
    "profile",
)
PROFILE_KIND: Final = "profile"
TRUST_KIND: Final = "trust"
# The profile row kinds this build decodes and rewrites.
RUN_KINDS: Final = (PROFILE_KIND, TRUST_KIND)
PROFILE_ROW_ID: Final = "p_profile"
# The rule id of the stated-link origin: a trust entry's `rule` names it, so no field
# rule may take it.
RESERVED_RULE_IDS: Final = frozenset({"text"})
LINK_FIELD_RULES_MAX: Final = 64  # not a setting: the rules one profile row holds
TRUST_ENTRIES_MAX: Final = 64  # not a setting: the trust rows of one source
# The live rows of the kinds this build runs that one source holds: its profile row and
# one row a trust entry.
PROFILE_ROWS_MAX: Final = 1 + TRUST_ENTRIES_MAX
FIELD_VALUES_MAX: Final = 100  # not a setting: the values one field rule reads of one item
# The keys of the profile row beside the profile's own: its version and digest.
_ROW_KEYS: Final = ("profile_version", "digest")
# The profile fields each digest class covers; `trust` joins every class.
CLASS_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    "links": ("link_edges", "person_edges", "links"),
}
_CLASS_DIGEST_CHARS: Final = 16

RuleId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]


def is_profile_kind(kind: str) -> bool:
    return kind in PROFILE_RULE_KINDS


def trust_row_id(entry_id: str) -> str:
    return f"p_trust_{entry_id}"


class ProfileUnreadable(Exception):
    """A stored profile row that does not decode: nothing is derived under it, and a
    retry reads the same row. `row` names it: its rule id, or the `trust` kind when each
    entry decodes and the policy does not (more entries than this build takes)."""

    def __init__(self, row: str, cause: str) -> None:
        super().__init__(f"{row}: {cause}")
        self.row = row


class LinkFieldRule(ClosedModel):
    """One stored metadata field whose values declare links from (or, `reverse`, to)
    the item."""

    id: RuleId
    # The stored metadata key to read; dots name nested keys, at most three parts.
    field: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]{1,40}(\.[A-Za-z0-9_-]{1,40}){0,2}$",
    )
    # A registered relation, inverse name or upstream spelling.
    relation: RelationName
    # What each value names: an address, an entity key, or a person (needs person_edges).
    to: Literal["address", "entity", "person"] = "address"
    # The address or key, with {value} exactly once; the value itself by default.
    template: str = Field("{value}", min_length=7, max_length=512)
    # The entity kind, required with to = entity.
    entity_kind: str | None = Field(None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    # true: the value names the from-end and this item the to-end.
    reverse: bool = False
    # Constant attributes, typed by the relation's attribute schema.
    attributes: dict[str, Annotated[str, Field(max_length=256)]] = Field(
        default_factory=dict, max_length=8, fail_fast=True
    )


class TrustEntry(ClosedModel):
    """An origin whose links are strong: every one of the fields it sets matches."""

    id: RuleId
    # A field rule id, `text` for links stated in text, or a later rule kind's id.
    rule: str | None = Field(None, min_length=1, max_length=64)
    # A metadata field name.
    field: str | None = Field(None, min_length=1, max_length=128)
    # A prefix of the owning item's canonical address, kept in canonical form (a web
    # address's scheme and host lower-cased), so it matches however its host was typed.
    container: str | None = Field(None, min_length=1, max_length=512)
    # The item's author, matched case-folded.
    author: str | None = Field(None, min_length=1, max_length=256)

    @field_validator("container")
    @classmethod
    def _canonical_container(cls, v: str | None) -> str | None:
        if v is None:
            return None
        try:
            return canonical(v)
        except ValueError as e:
            raise ValueError("an address prefix of an item") from e

    @model_validator(mode="after")
    def _matches_something(self) -> Self:
        if (self.rule, self.field, self.container, self.author) == (None, None, None, None):
            raise ValueError("a trust entry sets at least one of rule, field, container, author")
        return self


class SourceProfile(ClosedModel):
    """A source's link profile."""

    # Write links from this source's items at all (field rules and URLs in text).
    link_edges: bool = True
    # Allow field rules whose values name people; off by default.
    person_edges: bool = False
    # Metadata fields that declare links.
    links: list[LinkFieldRule] = Field(default_factory=list, max_length=LINK_FIELD_RULES_MAX)
    # Origins whose links are strong; the first entry that matches decides.
    trust: list[TrustEntry] = Field(default_factory=list, max_length=TRUST_ENTRIES_MAX)

    @model_validator(mode="after")
    def _ids_unique(self) -> Self:
        for key in list_keys(self):
            ids = [entry_id(e) for e in getattr(self, key)]
            if len(ids) != len(set(ids)):
                raise ValueError(f"{key}: each id once")
        return self


@dataclass(frozen=True, slots=True)
class StoredProfile:
    """A source's profile as stored: the defaults at version 0, when none is."""

    profile: SourceProfile
    version: int = 0
    # The whole profile's digest; '' at version 0.
    digest: str = ""
    # The profile row's version; 0 with none.
    row_version: int = 0
    # Keys of the profile row this build does not know, written back by an apply.
    extra: Mapping[str, Any] = field(default_factory=dict)


class RuleChanges(BaseModel):
    """The rule ids one key of a profile change adds, removes and changes."""

    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)


def canonical_json(value: Any) -> str:
    """`sha256_value`'s text of `value`, for where a length or a comparison needs it."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def list_keys(p: SourceProfile) -> list[str]:
    """The profile's rule lists, by field name: every list field of the model."""
    return [name for name in type(p).model_fields if isinstance(getattr(p, name), list)]


def _scalar_keys(p: SourceProfile) -> list[str]:
    return [name for name in type(p).model_fields if not isinstance(getattr(p, name), list)]


def entry_id(entry: Any) -> str:
    """A rule list entry's id: its `id`, or the entry itself in a list of strings."""
    return entry if isinstance(entry, str) else str(entry.id)


def digest(p: SourceProfile) -> str:
    """The whole profile's SHA-256 hex over its canonical JSON."""
    return sha256_value(p.model_dump(mode="json"))


def class_digests(p: SourceProfile, classes: Iterable[str]) -> dict[str, str]:
    """Each of `classes` -> the first 16 hex of the SHA-256 of its fields with `trust`;
    '' for a class this build does not know, which no rule of this profile drives."""
    dump = p.model_dump(mode="json")
    out: dict[str, str] = {}
    for c in classes:
        fields = CLASS_FIELDS.get(c)
        if fields is None:
            out[c] = ""
            continue
        covered = {f: dump[f] for f in (*fields, "trust")}
        out[c] = sha256_value(covered)[:_CLASS_DIGEST_CHARS]
    return out


def digest_text(classes: Mapping[str, str]) -> str:
    """`class=hex;class=hex`, sorted by class, '' parts left out: a derivation record's."""
    return ";".join(f"{c}={d}" for c, d in sorted(classes.items()) if d)


def digest_parts(record: str) -> dict[str, str]:
    """The inverse of `digest_text`; {} for ''."""
    parts = (p.partition("=") for p in record.split(";") if p)
    return {c: d for c, sep, d in parts if sep}


def digest_current(record: str, wanted: Mapping[str, str]) -> bool:
    """Whether a record's digest holds every class of `wanted` at its digest, a part it
    lacks reading as ''. Classes outside `wanted` are another build's: not compared."""
    parts = digest_parts(record)
    return all(parts.get(c, "") == d for c, d in wanted.items())


def audit_summary(p: SourceProfile) -> list[dict[str, Any]]:
    """What an audit row keeps of a profile: per rule its kind (the list key), id,
    version, and the SHA-256 and length of its canonical JSON; then the switches as one
    `profile`/`switches` entry. Never a rule's text."""
    dump = p.model_dump(mode="json")

    def summary(kind: str, rule_id: str, value: Any, version: int = 0) -> dict[str, Any]:
        text = canonical_json(value)
        return {
            "kind": kind,
            "id": rule_id,
            "version": version,
            "sha256": sha256_text(text),
            "length": len(text),
        }

    out = [
        summary(key, entry_id(e), raw, int(getattr(e, "version", 0) or 0))
        for key in list_keys(p)
        for e, raw in zip(getattr(p, key), dump[key], strict=True)
    ]
    switches = {k: dump[k] for k in _scalar_keys(p)}
    return [*out, summary(PROFILE_KIND, "switches", switches)]


def merge(stored: SourceProfile, sent: SourceProfile) -> SourceProfile:
    """The patch: each top-level key the caller sent replaces the stored value, a key
    left out keeps it (`model_fields_set`, so a default the caller did not send never
    counts as sent). The result is validated again."""
    return SourceProfile.model_validate(
        stored.model_dump(mode="json")
        | sent.model_dump(mode="json", include=set(sent.model_fields_set))
    )


def rule_changes(before: SourceProfile, after: SourceProfile) -> dict[str, RuleChanges]:
    """Per rule list key, the ids only `after` holds (added), only `before` holds
    (removed) and both hold with another canonical JSON (changed); `settings` names the
    scalar keys whose value differs under `changed`. Keys with no change are left out.
    Ids and key names only, never a rule's text."""
    out: dict[str, RuleChanges] = {}
    b_dump, a_dump = before.model_dump(mode="json"), after.model_dump(mode="json")
    for key in list_keys(after):
        was = {
            entry_id(e): canonical_json(r)
            for e, r in zip(getattr(before, key), b_dump[key], strict=True)
        }
        now = {
            entry_id(e): canonical_json(r)
            for e, r in zip(getattr(after, key), a_dump[key], strict=True)
        }
        changes = RuleChanges(
            added=[i for i in now if i not in was],
            removed=[i for i in was if i not in now],
            changed=[i for i in now if i in was and was[i] != now[i]],
        )
        if changes.added or changes.removed or changes.changed:
            out[key] = changes
    if moved := [k for k in _scalar_keys(after) if b_dump[k] != a_dump[k]]:
        out["settings"] = RuleChanges(changed=moved)
    return out


def encode(
    p: SourceProfile, version: int, *, extra: Mapping[str, Any]
) -> list[tuple[str, str, dict[str, Any]]]:
    """The rows of `p` at `version`, as (kind, rule id, value): the profile row, with the
    keys of `extra` a later build wrote kept, then one trust row per entry, whose
    `position` keeps the policy's order, which `decide` reads first match first."""
    dump = p.model_dump(mode="json")
    row = {
        **extra,
        "profile_version": version,
        "link_edges": dump["link_edges"],
        "person_edges": dump["person_edges"],
        "links": dump["links"],
        "digest": digest(p),
    }
    trust = [
        (TRUST_KIND, trust_row_id(entry["id"]), {**entry, "position": i})
        for i, entry in enumerate(dump["trust"])
    ]
    return [(PROFILE_KIND, PROFILE_ROW_ID, row), *trust]


def _value(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("value")
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError("a profile row's value is no object")
    return dict(value)


def decode(rows: Sequence[Mapping[str, Any]]) -> StoredProfile:
    """The profile the live rows of one source hold: the defaults with none. Rows of a
    kind this build does not run are skipped; keys of the profile row it does not know go
    to `extra`. ProfileUnreadable, naming the row, for a row that does not decode."""
    profile_row: Mapping[str, Any] | None = None
    trust: list[tuple[int, TrustEntry]] = []
    at = PROFILE_ROW_ID  # the row read when a decode fails
    try:
        for row in rows:
            kind = str(row.get("kind") or "")
            if kind == PROFILE_KIND and row.get("rule_id") == PROFILE_ROW_ID:
                profile_row = row
            elif kind == TRUST_KIND:
                at = str(row.get("rule_id") or "")
                value = _value(row)
                trust.append((int(value.pop("position", 0)), TrustEntry.model_validate(value)))
        if profile_row is None and not trust:
            return StoredProfile(SourceProfile())
        at = PROFILE_ROW_ID
        stored = _value(profile_row) if profile_row is not None else {}
        version = int(stored.get("profile_version") or 0)
        own = {k: stored.pop(k) for k in SourceProfile.model_fields if k in stored}
        extra = {k: v for k, v in stored.items() if k not in _ROW_KEYS}
        entries = [entry for _, entry in sorted(trust, key=lambda pe: pe[0])]
        try:
            profile = SourceProfile.model_validate({**own, "trust": entries})
        except PydanticValidationError as e:
            # Each entry decoded alone: a refusal of `trust` is of the entries as one policy.
            if any(err["loc"][:1] == ("trust",) for err in e.errors()):
                at = TRUST_KIND
            raise
    except (ValueError, TypeError) as e:  # a pydantic ValidationError is a ValueError
        raise ProfileUnreadable(at, type(e).__name__) from e
    row_version = int(profile_row.get("version") or 0) if profile_row is not None else 0
    return StoredProfile(profile, version, digest(profile), row_version, extra)

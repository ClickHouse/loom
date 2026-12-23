"""Source profiles (docs/architecture/links.md#profiles-and-trust): what a source's
items state beyond their text. Field rules turn stored metadata fields into declared
links, `link_edges` writes the links absolute URLs in the text state, `person_edges`
lets field rules name people, `extractors` run reference rules over each item's title
and body, `container` reads an item's own container and number from its address, and
`trust` names the origins whose links are strong.

A profile is stored as rows of the source's rules table under the kinds
`PROFILE_RULE_KINDS` reserves (docs/architecture/source-governance.md#profile-rows): one
`profile` row (`PROFILE_ROW_ID`) holding the switches, the field rules and the container
rule, one `trust` row per entry and one `reference` row per extractor. A build reads
and writes only the kinds it runs (`RUN_KINDS`): a row of another kind, and a key of the
`profile` row it does not know, are a later build's, kept as stored. Pure: no I/O."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, Discriminator, Field, Tag, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from server.core.hashing import canonical_json, sha256_text, sha256_value
from server.core.input_bounds import ClosedModel
from server.knowledge.domain import reference_rules
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import RelationName
from server.knowledge.domain.reference_rules import RULE_ID, ReferenceRule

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
REFERENCE_KIND: Final = "reference"
# The profile row kinds this build decodes and rewrites.
RUN_KINDS: Final = (PROFILE_KIND, TRUST_KIND, REFERENCE_KIND)
# The profile's lists stored one row an entry, by field, and the kind of their rows.
_LIST_KINDS: Final = {"trust": TRUST_KIND, "extractors": REFERENCE_KIND}
# The kinds stored one row an entry: an apply writes removed the rows of the entries a
# profile no longer holds.
ENTRY_KINDS: Final = tuple(_LIST_KINDS.values())
PROFILE_ROW_ID: Final = "p_profile"
# The rule id of the stated-link origin: a trust entry's `rule` names it, so no field
# rule may take it.
RESERVED_RULE_IDS: Final = frozenset({"text"})
LINK_FIELD_RULES_MAX: Final = 64  # not a setting: the rules one profile row holds
TRUST_ENTRIES_MAX: Final = 64  # not a setting: the trust rows of one source
# not a setting: the extractor entries one profile holds, past which no setting reaches
# (`knowledge_extractors_per_source_max` refuses fewer)
EXTRACTORS_MAX: Final = 512
# The live rows of the kinds this build runs that one source holds: its profile row, one
# row a trust entry and one row an extractor.
PROFILE_ROWS_MAX: Final = 1 + TRUST_ENTRIES_MAX + EXTRACTORS_MAX
FIELD_VALUES_MAX: Final = 100  # not a setting: the values one field rule reads of one item
# The keys of the profile row beside the profile's own: its version, its digest and the
# key kinds its extractors declare (`key_kinds`), which a search's source filter reads.
_ROW_KEYS: Final = ("profile_version", "digest", "key_kinds")
# The profile fields each digest class covers; `trust` joins every class but `keys`.
# The `extractors` class covers the effective extractors with a link or mention output
# and the container rule (`_extractors_covered`), the `keys` class those with a key
# output and the container rule (`_keys_covered`).
CLASS_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    "links": ("link_edges", "person_edges", "links"),
}
EXTRACTORS_CLASS: Final = "extractors"
KEYS_CLASS: Final = "keys"
_CLASS_DIGEST_CHARS: Final = 16

RuleId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]


def is_profile_kind(kind: str) -> bool:
    return kind in PROFILE_RULE_KINDS


def trust_row_id(entry_id: str) -> str:
    return f"p_trust_{entry_id}"


def reference_row_id(extractor_id: str) -> str:
    return f"p_reference_{extractor_id}"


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


class DefaultExtractor(ClosedModel):
    """One of the reference rules Loom ships, run at its shipped version."""

    default: str = Field(pattern=RULE_ID)

    @property
    def id(self) -> str:
        return self.default


def _extractor_tag(v: Any) -> str:
    if isinstance(v, dict):
        return "default" if "default" in v else "rule"
    return "default" if isinstance(v, DefaultExtractor) else "rule"


# An extractor entry: a shipped rule by id, or an inline reference rule.
ExtractorEntry = Annotated[
    Annotated[DefaultExtractor, Tag("default")] | Annotated[ReferenceRule, Tag("rule")],
    Discriminator(_extractor_tag),
]


class ContainerRule(ClosedModel):
    """How an item's own container and number are read from its address."""

    # RE2 over the item's canonical address: its named groups are the container's fields
    # (an owner and a repository, say), and a group named `number` is the item's number.
    pattern: str = Field(min_length=1, max_length=512)
    # The address prefix the container's items share, with {field} placeholders: the
    # highest known number of the container is read under it.
    prefix: str = Field(min_length=1, max_length=512)


class SourceProfile(ClosedModel):
    """A source's link profile."""

    # Write links from this source's items at all (field rules, URLs in text and
    # extractors).
    link_edges: bool = True
    # Allow field rules whose values name people; off by default.
    person_edges: bool = False
    # Metadata fields that declare links.
    links: list[LinkFieldRule] = Field(default_factory=list, max_length=LINK_FIELD_RULES_MAX)
    # Origins whose links are strong; the first entry that matches decides.
    trust: list[TrustEntry] = Field(default_factory=list, max_length=TRUST_ENTRIES_MAX)
    # Reference extractors run over each item's title and body, in this order: inline
    # rules, or Loom's defaults by id.
    extractors: list[ExtractorEntry] = Field(
        default_factory=list, max_length=EXTRACTORS_MAX, fail_fast=True
    )
    # How an item's own container and number are read from its address, so a bare
    # reference resolves in it; none by default.
    container: ContainerRule | None = None

    @model_validator(mode="after")
    def _ids_unique(self) -> Self:
        # An extractor's id repeated is the profile check's (`extractor_duplicate`), which
        # names the entry at fault.
        for key in list_keys(self):
            if key == "extractors":
                continue
            ids = [entry_id(e) for e in getattr(self, key)]
            if len(ids) != len(set(ids)):
                raise ValueError(f"{key}: each id once")
        return self


@dataclass(frozen=True, slots=True)
class StoredProfile:
    """A source's profile as stored: the defaults at version 0, when none is."""

    profile: SourceProfile
    version: int = 0
    # Keys of the profile row this build does not know, written back by an apply.
    extra: Mapping[str, Any] = field(default_factory=dict)


class RuleChanges(BaseModel):
    """The rule ids one key of a profile change adds, removes and changes."""

    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)


def list_keys(p: SourceProfile) -> list[str]:
    """The profile's rule lists, by field name: every list field of the model."""
    return [name for name in type(p).model_fields if isinstance(getattr(p, name), list)]


def _scalar_keys(p: SourceProfile) -> list[str]:
    return [name for name in type(p).model_fields if not isinstance(getattr(p, name), list)]


def entry_id(entry: Any) -> str:
    """A rule list entry's id: its `id` (a default extractor's is the id it names), or the
    entry itself in a list of strings."""
    return entry if isinstance(entry, str) else str(entry.id)


ExtractorOrigin = Literal["default", "deployment"]


@dataclass(frozen=True, slots=True)
class ExtractorSpec:
    """One extractor a profile runs: where its rule comes from, and the rule."""

    origin: ExtractorOrigin
    rule: ReferenceRule

    @property
    def label(self) -> str:
        """`<origin>/<id>@<version>`: the extractor's name in counters and previews."""
        return f"{self.origin}/{self.rule.id}@{self.rule.version}"

    @property
    def rule_json(self) -> str:
        """The rule's canonical JSON, the compile cache's key and the digest's input:
        built where it is read, so a reader of ids and versions alone builds none."""
        return reference_rules.canonical_json(self.rule)

    @property
    def emits_keys(self) -> bool:
        """Whether it has a key output, which the write path stores."""
        return any(o.type == "key" for o in self.rule.output)

    @property
    def asserts(self) -> bool:
        """Whether it has a link or mention output, which a derive asserts."""
        return any(o.type != "key" for o in self.rule.output)


def extractor_specs(
    entries: Sequence[DefaultExtractor | ReferenceRule], defaults: Sequence[ReferenceRule]
) -> tuple[ExtractorSpec, ...]:
    """The extractors a profile's entries run, in profile order: a `{default: id}` entry
    runs the shipped rule of that id (origin `default`) and an inline rule runs as given
    (origin `deployment`). A default this build does not ship, a later build's, runs
    nothing: the profile check refuses one sent."""
    shipped = {r.id: r for r in defaults}
    out: list[ExtractorSpec] = []
    for e in entries:
        if isinstance(e, ReferenceRule):
            out.append(ExtractorSpec("deployment", e))
        elif (rule := shipped.get(e.default)) is not None:
            out.append(ExtractorSpec("default", rule))
    return tuple(out)


def digest(p: SourceProfile) -> str:
    """The whole profile's SHA-256 hex over its canonical JSON."""
    return sha256_value(p.model_dump(mode="json"))


def class_digests(p: SourceProfile, classes: Iterable[str]) -> dict[str, str]:
    """Each of `classes` -> the first 16 hex of the SHA-256 of its fields with `trust`
    (the `keys` class without: a key carries no authority); '' for a class this build
    does not know, for the `extractors` class of a profile whose derive runs no extractor
    and for the `keys` class of one with no key output, so no rule of this profile drives
    it."""
    dump = p.model_dump(mode="json")
    out: dict[str, str] = {}
    for c in classes:
        if c == EXTRACTORS_CLASS:
            covered = _extractors_covered(p, dump)
        elif c == KEYS_CLASS:
            covered = _keys_covered(p, dump)
        elif (fields := CLASS_FIELDS.get(c)) is not None:
            covered = {f: dump[f] for f in (*fields, "trust")}
        else:
            covered = None
        out[c] = sha256_value(covered)[:_CLASS_DIGEST_CHARS] if covered is not None else ""
    return out


def _extractors_covered(p: SourceProfile, dump: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the `extractors` class digests: the canonical JSON of each effective extractor
    with a link or mention output, the ones a derive runs, in profile order (a default at
    its shipped version, so a new shipped version is a change), the container rule and
    `trust`; None when the derive runs no extractor. An extractor whose outputs are all
    keys is the `keys` class's alone, so a change to it derives no copy again."""
    specs = extractor_specs(p.extractors, reference_rules.default_rules())
    rules = [[s.origin, s.rule_json] for s in specs if s.asserts]
    if not rules:
        return None
    return {"extractors": rules, "container": dump["container"], "trust": dump["trust"]}


def _keys_covered(p: SourceProfile, dump: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the `keys` class digests: the container rule and the canonical JSON of each
    effective extractor with a key output, so a change to any field a key match reads
    moves it, in profile order, as they share the item's match limit and scan budget in
    that order (`extraction.key_matches`); None when no extractor has a key output."""
    specs = extractor_specs(p.extractors, reference_rules.default_rules())
    keyed = [s.rule_json for s in specs if s.emits_keys]
    return {"keys": keyed, "container": dump["container"]} if keyed else None


def key_kinds(p: SourceProfile) -> list[str]:
    """The key kinds the effective extractors of `p` declare in their key outputs,
    sorted, each once: what the profile row holds for a search that names one in `kinds`."""
    specs = extractor_specs(p.extractors, reference_rules.default_rules())
    return sorted({o.kind for s in specs for o in s.rule.output if o.type == "key"})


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
    keys of `extra` a later build wrote kept and the key kinds of its extractors
    (`key_kinds`), then one trust row per entry, whose `position` keeps the policy's
    order, which `decide` reads first match first, then one reference row per extractor,
    its entry's canonical JSON under `rule` and its `position` keeping the profile's
    order, which the per-item cap reads first first."""
    dump = p.model_dump(mode="json")
    row = {
        **extra,
        "profile_version": version,
        "link_edges": dump["link_edges"],
        "person_edges": dump["person_edges"],
        "links": dump["links"],
        "container": dump["container"],
        "digest": digest(p),
        "key_kinds": key_kinds(p),
    }
    trust = [
        (TRUST_KIND, trust_row_id(entry["id"]), {**entry, "position": i})
        for i, entry in enumerate(dump["trust"])
    ]
    references = [
        (REFERENCE_KIND, reference_row_id(entry_id(e)), {"rule": _entry_json(e), "position": i})
        for i, e in enumerate(p.extractors)
    ]
    return [(PROFILE_KIND, PROFILE_ROW_ID, row), *trust, *references]


def _entry_json(entry: DefaultExtractor | ReferenceRule) -> str:
    """An extractor entry's canonical JSON, a rule's without the fields at their default
    (`reference_rules.canonical_json`), so a field a later build adds changes no row."""
    if isinstance(entry, DefaultExtractor):
        return canonical_json({"default": entry.default})
    return reference_rules.canonical_json(entry)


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
    extractors: list[tuple[int, Any]] = []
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
            elif kind == REFERENCE_KIND:
                at = str(row.get("rule_id") or "")
                value = _value(row)
                extractors.append((int(value.get("position", 0)), json.loads(value["rule"])))
        if profile_row is None and not trust and not extractors:
            return StoredProfile(SourceProfile())
        at = PROFILE_ROW_ID
        stored = _value(profile_row) if profile_row is not None else {}
        version = int(stored.get("profile_version") or 0)
        own = {k: stored.pop(k) for k in SourceProfile.model_fields if k in stored}
        extra = {k: v for k, v in stored.items() if k not in _ROW_KEYS}
        entries = [entry for _, entry in sorted(trust, key=lambda pe: pe[0])]
        rules = [entry for _, entry in sorted(extractors, key=lambda pe: pe[0])]
        try:
            profile = SourceProfile.model_validate({**own, "trust": entries, "extractors": rules})
        except PydanticValidationError as e:
            # Each entry decoded alone: a refusal of a list read from rows of one kind is of
            # its entries as one list, so it names the kind.
            for key, kind in _LIST_KINDS.items():
                if any(err["loc"][:1] == (key,) for err in e.errors()):
                    at = kind
            raise
    except (ValueError, TypeError, KeyError) as e:  # a pydantic ValidationError is a ValueError
        raise ProfileUnreadable(at, type(e).__name__) from e
    return StoredProfile(profile, version, extra)

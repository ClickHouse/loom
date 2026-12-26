"""Source profiles (docs/architecture/links.md#profiles-and-trust): what a source's
items state beyond their text. Field rules turn stored metadata fields into declared
links, `link_edges` writes the links absolute URLs in the text state, `person_edges`
lets field rules name people, `extractors` run reference rules over each item's title
and body, `container` reads an item's own container and number from its address,
`facets` read typed field values of each item (`server.knowledge.domain.facets`),
`blocks` read marked machine blocks (`server.knowledge.domain.machine_blocks`),
`boilerplate` strips template text before an item is stored, `trust` names the origins
whose links are strong, `unresolvable_schemes` the schemes whose link targets the link
target check never looks up (`link_checks`), and `backports` name the pull requests a
`github` source's pull requests carry to an older line.

A profile is stored as rows of the source's rules table under the kinds
`PROFILE_RULE_KINDS` reserves (docs/architecture/source-governance.md#profile-rows): one
`profile` row (`PROFILE_ROW_ID`) holding the switches, the field rules, the container
rule and the backport rules, one `trust` row per entry, one `reference` row per
extractor, one `facet` row per facet rule, one `machine_block` row per block rule and
one `boilerplate` row per strip rule. A build reads and writes only the kinds it runs
(`RUN_KINDS`): a row of another kind, a key of the `profile` row and a facet rule of a
kind it does not know are a later build's, kept as stored, the facet rule's position
moved only to keep its place among the rules this build reads. Pure: no I/O."""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, Discriminator, Field, Tag, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from server.core.hashing import canonical_json, sha256_text, sha256_value
from server.core.input_bounds import ClosedModel
from server.knowledge.domain import facets as facet_rules
from server.knowledge.domain import reference_rules
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.facets import BLOCK_RULE_ID_PATTERN, FacetRule, FacetType
from server.knowledge.domain.item_links import RelationName
from server.knowledge.domain.link_checks import UNRESOLVABLE_SCHEMES_MAX
from server.knowledge.domain.reference_rules import RULE_ID, ReferenceRule
from server.settings.catalog import FACET_RULES_CEILING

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
FACET_KIND: Final = "facet"
BLOCK_KIND: Final = "machine_block"
BOILERPLATE_KIND: Final = "boilerplate"
# The profile's lists stored one row an entry, by field, and the kind of their rows.
_LIST_KINDS: Final = {
    "trust": TRUST_KIND,
    "extractors": REFERENCE_KIND,
    "facets": FACET_KIND,
    "blocks": BLOCK_KIND,
    "boilerplate": BOILERPLATE_KIND,
}
# The kinds stored one row an entry: an apply writes removed the rows of the entries a
# profile no longer holds.
ENTRY_KINDS: Final = tuple(_LIST_KINDS.values())
# The profile row kinds this build decodes and rewrites.
RUN_KINDS: Final = (PROFILE_KIND, *ENTRY_KINDS)
PROFILE_ROW_ID: Final = "p_profile"
# The rule id of the stated-link origin: a trust entry's `rule` names it, so no field
# rule may take it.
RESERVED_RULE_IDS: Final = frozenset({"text"})
LINK_FIELD_RULES_MAX: Final = 64  # not a setting: the rules one profile row holds
TRUST_ENTRIES_MAX: Final = 64  # not a setting: the trust rows of one source
# not a setting: the extractor entries one profile holds, past which no setting reaches
# (`knowledge_extractors_per_source_max` refuses fewer)
EXTRACTORS_MAX: Final = 512
BLOCK_RULES_MAX: Final = 16  # not a setting: a profile is a reviewed document
BLOCK_FIELDS_MAX: Final = 32  # not a setting: as BLOCK_RULES_MAX
BOILERPLATE_RULES_MAX: Final = 32  # not a setting: as BLOCK_RULES_MAX
# The block and strip rules a stored profile may hold, past the bounds an apply checks,
# so a later build that raises those bounds leaves this one's decode whole.
_BLOCK_RULES_CEILING: Final = 4 * BLOCK_RULES_MAX
_BOILERPLATE_RULES_CEILING: Final = 4 * BOILERPLATE_RULES_MAX
# The live rows of the kinds this build runs that one source holds: its profile row, one
# row a trust entry, one row an extractor, one row a facet rule, a block rule and a strip
# rule.
PROFILE_ROWS_MAX: Final = (
    1
    + TRUST_ENTRIES_MAX
    + EXTRACTORS_MAX
    + FACET_RULES_CEILING
    + _BLOCK_RULES_CEILING
    + _BOILERPLATE_RULES_CEILING
)
FIELD_VALUES_MAX: Final = 100  # not a setting: the values one field rule reads of one item
BACKPORT_RULES_MAX: Final = 16  # not a setting: the backport rules one profile row holds
BACKPORT_LABELS_MAX: Final = 8  # not a setting: the labels one backport rule requires
# The keys of the profile row beside the profile's own: its version, its digest and the
# key kinds its extractors declare (`key_kinds`), which a search's source filter reads.
_ROW_KEYS: Final = ("profile_version", "digest", "key_kinds")
# The profile fields each digest class covers; `trust` joins every class but `keys`.
# The `extractors` class covers the effective extractors with a link or mention output
# and the container rule (`_extractors_covered`), the `keys` class those with a key
# output and the container rule (`_keys_covered`).
CLASS_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    "links": ("link_edges", "person_edges", "links", "backports"),
}
EXTRACTORS_CLASS: Final = "extractors"
KEYS_CLASS: Final = "keys"
FACETS_CLASS: Final = "facets"
BLOCKS_CLASS: Final = "blocks"
# The facet rule kinds the `blocks` class digests rather than `facets`: a build without
# that class keeps a rule of these kinds as stored and runs none (`unread_facets`), so
# its `facets` digest, over the rules it runs, is this build's.
BLOCKS_FACET_KINDS: Final = frozenset({"block", "stack_signature", "dictionary"})
# The part of a derivation record that names the text its derive read: SERVED_TEXT, the
# text a read serves (`item_links_write.served_text`). No profile field drives it, so it
# is no class of `class_digests`; a record an earlier build wrote holds none
# (`with_text`).
TEXT_CLASS: Final = "text"
SERVED_TEXT: Final = "served"
_CLASS_DIGEST_CHARS: Final = 16
# The characters of a strip rule's digest in a stored item's `stripped_by` entries.
_STRIP_DIGEST_CHARS: Final = 8
# The stored item's metadata keys a strip writes: the rules that removed text from it,
# each `<id>@<digest of the rule>`, the digest of the strip rules it was written under
# ('' for none), and the pattern matches left past the bound, when any were.
STRIPPED_BY_KEY: Final = "stripped_by"
STRIP_PROFILE_KEY: Final = "strip_profile"
STRIP_CAPPED_KEY: Final = "strip_capped"
# The profile fields a digest and the profile row carry only when set.
_DIGESTED_WHEN_SET: Final[tuple[str, ...]] = ("unresolvable_schemes", "backports")

RuleId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]


def is_profile_kind(kind: str) -> bool:
    return kind in PROFILE_RULE_KINDS


def trust_row_id(entry_id: str) -> str:
    return f"p_trust_{entry_id}"


def reference_row_id(extractor_id: str) -> str:
    return f"p_reference_{extractor_id}"


def facet_row_id(rule_id: str) -> str:
    return f"p_facet_{rule_id}"


def block_row_id(rule_id: str) -> str:
    return f"p_block_{rule_id}"


def boilerplate_row_id(rule_id: str) -> str:
    return f"p_boilerplate_{rule_id}"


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


class BackportRule(ClosedModel):
    """A rule naming a `github` source's pull requests that carry another to an older line:
    those whose head branch matches `head_branch` whole and whose title, without its
    `#<n> ` prefix, holds a match of `title` (each when set), and that carry every one of
    `labels`. The group `n` of the pattern `reference` names gives the original's number."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    # RE2, matched against the whole head branch name.
    head_branch: str | None = Field(None, min_length=1, max_length=512)
    # RE2, searched in the title.
    title: str | None = Field(None, min_length=1, max_length=512)
    labels: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=BACKPORT_LABELS_MAX
    )
    # The pattern whose group `n` is the original pull request's number.
    reference: Literal["head_branch", "title"]

    @property
    def id(self) -> str:
        return self.name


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


# A block field's key.
BLOCK_KEY: Final = r"^[a-z][a-z0-9_]{0,63}$"
_BLOCK_KEY_RE: Final = re.compile(BLOCK_KEY)


class BlockLink(ClosedModel):
    """The links a block field's value states: the identifiers a profile extractor
    accepts in it, under a registered relation."""

    relation: RelationName
    # An extractor id of the profile's `extractors`.
    extractor: str = Field(pattern=RULE_ID)


class BlockFieldDef(ClosedModel):
    """One key a block declares: the type its values parse to, and the links they state."""

    type: FacetType
    # A list value writes one facet value per element.
    multi: bool = False
    link: BlockLink | None = None


# The values one block key allows.
_EnumValues = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=facet_rules.VALUE_CHARS_MAX)]],
    Field(max_length=facet_rules.ENUM_VALUES_MAX),
]


class BlockRule(ClosedModel):
    """A machine block: a fenced block whose info string's first word is `marker`, or an
    HTML comment whose first word is `marker`, holding `key: value` lines (`kv`), YAML or
    a JSON object. Only a block by one of `authors` sets facets."""

    id: str = Field(pattern=BLOCK_RULE_ID_PATTERN)
    version: int = Field(ge=1, le=1_000_000)
    # Matched without regard to case.
    marker: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
    format: Literal["kv", "yaml", "json"]
    # The keys it reads, each a lowercase word; a key it does not declare is ignored.
    fields: dict[str, BlockFieldDef] = Field(
        min_length=1, max_length=BLOCK_FIELDS_MAX, fail_fast=True
    )
    # The values a key allows; a block holding another is invalid.
    enums: dict[str, _EnumValues] = Field(
        default_factory=dict, max_length=BLOCK_FIELDS_MAX, fail_fast=True
    )
    # The keys a valid block holds.
    required: list[Annotated[str, Field(pattern=BLOCK_KEY)]] = Field(
        default_factory=list, max_length=BLOCK_FIELDS_MAX
    )
    # Whose blocks set facets, matched case-folded: an email (an entry holding `@`), a
    # user id, or `name:<display name>`, each against the author's key of its own kind
    # (`machine_blocks.listed_key`); none trusts nobody.
    authors: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=256
    )

    @field_validator("fields", "enums")
    @classmethod
    def _keys(cls, v: dict[str, Any]) -> dict[str, Any]:
        if any(not _BLOCK_KEY_RE.fullmatch(k) for k in v):
            raise ValueError("a key is a lowercase word of at most 64 characters")
        return v


class BoilerplateRule(ClosedModel):
    """Template text stripped from each item before it is stored: a heading's whole
    section, or each match of an RE2 pattern. Exactly one of the two."""

    id: str = Field(pattern=BLOCK_RULE_ID_PATTERN)
    # The heading whose section is removed, matched without regard to case and spacing.
    heading: str | None = Field(None, min_length=1, max_length=200)
    pattern: str | None = Field(None, min_length=1, max_length=1_000)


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
    # Typed field values read of each item, in this order: the first rule that yields a
    # value sets its field.
    facets: list[FacetRule] = Field(
        default_factory=list, max_length=FACET_RULES_CEILING, fail_fast=True
    )
    # Machine blocks read of each item, which set facets and state links.
    blocks: list[BlockRule] = Field(
        default_factory=list, max_length=_BLOCK_RULES_CEILING, fail_fast=True
    )
    # Template text stripped from each item before it is stored.
    boilerplate: list[BoilerplateRule] = Field(
        default_factory=list, max_length=_BOILERPLATE_RULES_CEILING, fail_fast=True
    )
    # Schemes whose targets this source never resolves (a retired tracker, an outside site
    # as https://<host>): links to them are counted apart and never looked up.
    unresolvable_schemes: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list, max_length=UNRESOLVABLE_SCHEMES_MAX
    )
    # The pull requests a `github` source's pull requests backport, in this order: the
    # first rule that matches decides.
    backports: list[BackportRule] = Field(default_factory=list, max_length=BACKPORT_RULES_MAX)

    @model_validator(mode="after")
    def _ids_unique(self) -> Self:
        # An extractor's id or a backport rule's name repeated is the profile check's
        # (`extractor_duplicate`, `backport_rule_invalid`), which names the entry at fault.
        for key in list_keys(self):
            if key in ("extractors", "backports"):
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
    # The stored facet rules of a kind this build does not read, row id -> stored value
    # with its `position`: kept by an apply where they stand among the rules it reads
    # (`encode`), and counted `rule_unknown` on each item a derive reads.
    unread_facets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # The stored position of each facet rule this build reads, by rule id: the unread
    # rules it follows.
    facet_positions: Mapping[str, int] = field(default_factory=dict)
    # The profile row's version, which each apply raises to its time in nanoseconds since
    # the epoch; 0 with no row. Not compared: it says when, not what, the profile is.
    row_version: int = field(default=0, compare=False)

    def unread_facet_rules(self) -> frozenset[str]:
        """The rule ids of `unread_facets`, whose live values a derive keeps."""
        return frozenset(r.removeprefix(facet_row_id("")) for r in self.unread_facets)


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


def _dumped(p: SourceProfile) -> dict[str, Any]:
    """The profile's JSON, a field of `_DIGESTED_WHEN_SET` left out while empty, so a
    profile without one digests alike on a build that predates it."""
    dump = p.model_dump(mode="json")
    for name in _DIGESTED_WHEN_SET:
        if not dump[name]:
            del dump[name]
    return dump


def digest(p: SourceProfile) -> str:
    """The whole profile's SHA-256 hex over its canonical JSON (`_dumped`)."""
    return sha256_value(_dumped(p))


def class_digests(p: SourceProfile, classes: Iterable[str]) -> dict[str, str]:
    """Each of `classes` -> the first 16 hex of the SHA-256 of its fields with `trust`
    (the `keys` class without: a key carries no authority); '' for a class this build
    does not know, for the `extractors` class of a profile whose derive runs no extractor,
    for the `keys` class of one with no key output, for the `facets` class of one with no
    facet rule outside BLOCKS_FACET_KINDS and for the `blocks` class of one with no block
    rule, strip rule or facet rule of those kinds, so no rule of this profile drives it.
    The `links` class covers `backports` only while the profile holds one (`_dumped`)."""
    dump = _dumped(p)
    facets, blocks_facets = _facets_split(dump["facets"])
    out: dict[str, str] = {}
    for c in classes:
        if c == EXTRACTORS_CLASS:
            covered = _extractors_covered(p, dump)
        elif c == KEYS_CLASS:
            covered = _keys_covered(p, dump)
        elif c == FACETS_CLASS:
            covered = {"facets": facets, "trust": dump["trust"]} if facets else None
        elif c == BLOCKS_CLASS:
            covered = (
                {
                    "blocks": dump["blocks"],
                    "boilerplate": dump["boilerplate"],
                    "facets": blocks_facets,
                    "trust": dump["trust"],
                }
                if p.blocks or p.boilerplate or blocks_facets
                else None
            )
        elif (fields := CLASS_FIELDS.get(c)) is not None:
            covered = {f: dump[f] for f in (*fields, "trust") if f in dump}
        else:
            covered = None
        out[c] = sha256_value(covered)[:_CLASS_DIGEST_CHARS] if covered is not None else ""
    return out


def _facets_split(rules: list[dict[str, Any]]) -> tuple[list[Any], list[Any]]:
    """A profile's facet rules as dumped, in order and without their field class, which
    changes how a value is served and not the values stored: those the `facets` class
    digests, and those of BLOCKS_FACET_KINDS, which the `blocks` class digests."""
    facets: list[Any] = []
    blocks_facets: list[Any] = []
    for r in rules:
        rule = {k: v for k, v in r.items() if k != "field_class"}
        (blocks_facets if r["rule"]["kind"] in BLOCKS_FACET_KINDS else facets).append(rule)
    return facets, blocks_facets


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


def _rule_json(rule: BaseModel) -> dict[str, Any]:
    """A rule without the fields at their default, so a field a later build adds changes
    neither its row nor a digest over it."""
    return rule.model_dump(mode="json", exclude_defaults=True)


def boilerplate_digest(p: SourceProfile) -> str:
    """The first 16 hex of the SHA-256 of the profile's strip rules alone, which a stored
    item's `strip_profile` names; '' with none. A block rule's change moves the `blocks`
    class digest and not this one, so it strips nothing again."""
    if not p.boilerplate:
        return ""
    return sha256_value([_rule_json(r) for r in p.boilerplate])[:_CLASS_DIGEST_CHARS]


def facets_digest(p: SourceProfile) -> str:
    """The first 16 hex of the SHA-256 of the profile's facet rules of every kind, which
    their compiled patterns are cached by; '' with none."""
    if not p.facets:
        return ""
    return sha256_value([_rule_json(r) for r in p.facets])[:_CLASS_DIGEST_CHARS]


def strip_entry(rule: BoilerplateRule) -> str:
    """`<id>@<digest>`: how a stored item's `stripped_by` names a rule that removed some
    of its text, so a rule changed under the same id names another one."""
    return f"{rule.id}@{sha256_value(_rule_json(rule))[:_STRIP_DIGEST_CHARS]}"


def strip_entries(p: SourceProfile) -> frozenset[str]:
    """The `stripped_by` entries of the profile's strip rules: read once by a caller
    that checks many stored items (`needs_refetch`)."""
    return frozenset(strip_entry(r) for r in p.boilerplate)


def stripped_by(metadata: Mapping[str, Any]) -> list[str]:
    """The `stripped_by` entries a stored item's metadata holds; [] for none."""
    held = metadata.get(STRIPPED_BY_KEY)
    return [str(e) for e in held] if isinstance(held, list) else []


def needs_refetch(stripped_by: Iterable[str], entries: AbstractSet[str]) -> bool:
    """Whether a stored item stripped by the rules `stripped_by` names lacks text a
    profile keeps whose strip rules are `entries` (`strip_entries`): one of those rules
    is gone from it, or changed. Only the upstream holds that text; any other stored
    item is stripped again from its stored text."""
    return not entries >= set(stripped_by)


def key_kinds(p: SourceProfile) -> list[str]:
    """The key kinds the effective extractors of `p` declare in their key outputs,
    sorted, each once: what the profile row holds for a search that names one in `kinds`."""
    specs = extractor_specs(p.extractors, reference_rules.default_rules())
    return sorted({o.kind for s in specs for o in s.rule.output if o.type == "key"})


def with_text(digests: Mapping[str, str], served: bool) -> dict[str, str]:
    """`digests` with the `text` part at SERVED_TEXT when `served`: what every derive of
    this build stamps, and what a record must hold to be current once every live replica
    derives from the text a read serves. Before that the part is not compared, so a
    record a build that derives from the stored text wrote, which holds none, reads as
    current as one this build wrote."""
    return {**digests, TEXT_CLASS: SERVED_TEXT} if served else dict(digests)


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


def default_facets(
    defaults: SourceProfile, ids: AbstractSet[str], fields: AbstractSet[str]
) -> list[FacetRule]:
    """The default facet rules of a source's kind (`defaults`, never stored) that a
    source applies whose own facet rules, read or unread, have the ids `ids` and fill
    `fields`: each whose id and field none of them has. A default left out this way is
    the source's to state, so one field keeps one type."""
    return [r for r in defaults.facets if r.id not in ids and r.field not in fields]


def with_defaults(
    stored: StoredProfile, defaults: SourceProfile | None, *, links: bool
) -> StoredProfile:
    """`stored` as a derive applies it, with its kind's default rules (`defaults`, never
    stored). The default facet rules it applies (`default_facets`) come first, then its
    own. With `links`, the default field rules and extractors whose id no field rule or
    extractor of its own takes, in either list, follow its own, so one id keeps one
    origin, then the default trust entries whose id no trust entry of its own takes, and
    the default container rule applies while it states none. A default trust entry whose
    rule a field rule or extractor of its own replaces is left out with that rule, so the
    replacement's links are strong only by its own trust. A change of the defaults
    changes the digests of their classes, which derives the source's copies again."""
    if defaults is None:
        return stored
    p = stored.profile
    update: dict[str, Any] = {}
    unread = stored.unread_facets.values()
    if facets := default_facets(
        defaults,
        {r.id for r in p.facets} | stored.unread_facet_rules(),
        {r.field for r in p.facets} | {str(v.get("field") or "") for v in unread},
    ):
        update["facets"] = [*facets, *p.facets]
    if links:
        replaced = {entry_id(e) for e in (*p.links, *p.extractors)}
        trusted = {t.id for t in p.trust}
        offered: dict[str, Sequence[Any]] = {
            "links": [r for r in defaults.links if r.id not in replaced],
            "trust": [t for t in defaults.trust if t.rule not in replaced and t.id not in trusted],
            "extractors": [e for e in defaults.extractors if entry_id(e) not in replaced],
        }
        for key, added in offered.items():
            if added:
                update[key] = [*getattr(p, key), *added]
        if p.container is None and defaults.container is not None:
            update["container"] = defaults.container
    if not update:
        return stored
    # Not validated again: the defaults are never stored, and the stored bound is not theirs.
    return replace(stored, profile=p.model_copy(update=update))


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
    p: SourceProfile,
    version: int,
    *,
    extra: Mapping[str, Any],
    stored: StoredProfile | None = None,
) -> list[tuple[str, str, dict[str, Any]]]:
    """The rows of `p` at `version`, as (kind, rule id, value): the profile row, with the
    keys of `extra` a later build wrote kept and the key kinds of its extractors
    (`key_kinds`), then one trust row per entry, whose `position` keeps the policy's
    order, which `decide` reads first match first, then one reference row per extractor,
    its entry's canonical JSON under `rule` and its `position` keeping the profile's
    order, which the per-item cap reads first first, then one facet row per facet rule,
    the rule's own keys (`field` and `type` among them, which a reader of the rows takes
    without decoding the rule) and its `position`, which the fall-through between rules
    of one field reads, then one `machine_block` row per block rule and one `boilerplate`
    row per strip rule, each the rule's own keys and its `position`. Over the profile as
    `stored`, the stored facet rules of a kind this build does not read keep their place
    among the rules it reads (`_facet_rows`), so a later build reads every rule in the
    order it stored them. A field of `_DIGESTED_WHEN_SET`, the backport rules among them,
    rides the profile row while it is set."""
    dump = _dumped(p)
    row = {
        **extra,
        "profile_version": version,
        "link_edges": dump["link_edges"],
        "person_edges": dump["person_edges"],
        "links": dump["links"],
        "container": dump["container"],
        "digest": digest(p),
        "key_kinds": key_kinds(p),
        **{name: dump[name] for name in _DIGESTED_WHEN_SET if name in dump},
    }
    trust = [
        (TRUST_KIND, trust_row_id(entry["id"]), {**entry, "position": i})
        for i, entry in enumerate(dump["trust"])
    ]
    references = [
        (REFERENCE_KIND, reference_row_id(entry_id(e)), {"rule": _entry_json(e), "position": i})
        for i, e in enumerate(p.extractors)
    ]
    facets = _facet_rows(p.facets, stored)
    blocks = [
        (BLOCK_KIND, block_row_id(r.id), {**_rule_json(r), "position": i})
        for i, r in enumerate(p.blocks)
    ]
    strips = [
        (BOILERPLATE_KIND, boilerplate_row_id(r.id), {**_rule_json(r), "position": i})
        for i, r in enumerate(p.boilerplate)
    ]
    return [(PROFILE_KIND, PROFILE_ROW_ID, row), *trust, *references, *facets, *blocks, *strips]


def _facet_rows(
    rules: Sequence[FacetRule], stored: StoredProfile | None
) -> list[tuple[str, str, dict[str, Any]]]:
    """A row per facet rule, without the fields at their default, so a field a later
    build adds changes no row, and the row of each stored rule of a kind this build does
    not read whose position has to move.

    The rules keep their order, and the unread rules keep theirs and their place among
    the rules read. A stored rule follows as many unread rules as it did when stored, or
    as many as the stored rule before it follows, when the change put it after that one;
    a new rule follows as many as the next stored rule does, or every unread rule when
    none comes after it. The rows are then numbered in that order: an unread rule keeps
    its stored position, and so its row, unless a rule before it took that position."""
    # (row id, value, stored position) of each unread rule, in stored order
    unread = sorted(
        (
            (row_id, value, int(value["position"]))
            for row_id, value in (stored.unread_facets if stored else {}).items()
        ),
        key=lambda u: u[2],
    )
    stops = [stop for _, _, stop in unread]
    known = stored.facet_positions if stored else {}
    # How many unread rules each rule follows; never fewer than the rule before it.
    ahead: list[int] = []
    new = 0  # the new rules since the last stored one, which follow as many as the next
    for r in rules:
        if r.id not in known:
            new += 1
            continue
        n = max(ahead[-1] if ahead else 0, bisect_left(stops, known[r.id]))
        ahead += [n] * (new + 1)
        new = 0
    ahead += [len(unread)] * new
    # Every rule after the unread rules it follows, with no stored position.
    joint: list[tuple[str, Mapping[str, Any], int | None]] = []
    taken = 0  # the unread rules placed
    for r, n in zip(rules, ahead, strict=True):
        joint += unread[taken:n]
        taken = n
        joint.append((facet_row_id(r.id), r.model_dump(mode="json", exclude_defaults=True), None))
    joint += unread[taken:]
    out: list[tuple[str, str, dict[str, Any]]] = []
    at = -1  # the last position taken
    for row_id, value, stop in joint:
        if stop is not None and stop > at:
            at = stop  # its row stays as stored
            continue
        at += 1
        out.append((FACET_KIND, row_id, {**value, "position": at}))
    return out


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
    to `extra`, the stored values of facet rules of a kind it does not read to
    `unread_facets`, and the positions of those it reads to `facet_positions`.
    ProfileUnreadable, naming the row, for a row that does not decode."""
    profile_row: Mapping[str, Any] | None = None
    held: dict[str, list[tuple[int, Any]]] = {kind: [] for kind in ENTRY_KINDS}
    unread: dict[str, dict[str, Any]] = {}
    at = PROFILE_ROW_ID  # the row read when a decode fails
    try:
        for row in rows:
            kind = str(row.get("kind") or "")
            if kind == PROFILE_KIND and row.get("rule_id") == PROFILE_ROW_ID:
                profile_row = row
            elif kind in held:
                at = str(row.get("rule_id") or "")
                value = _value(row)
                position = int(value.pop("position", 0))
                rule = _rule_of(kind, value)
                if kind == FACET_KIND and rule is None:
                    unread[at] = {**value, "position": position}
                else:
                    held[kind].append((position, rule))
        if profile_row is None and not any(held.values()):
            return StoredProfile(SourceProfile(), unread_facets=unread)
        at = PROFILE_ROW_ID
        stored = _value(profile_row) if profile_row is not None else {}
        row_version = int(profile_row.get("version") or 0) if profile_row is not None else 0
        version = int(stored.get("profile_version") or 0)
        own = {k: stored.pop(k) for k in SourceProfile.model_fields if k in stored}
        extra = {k: v for k, v in stored.items() if k not in _ROW_KEYS}
        try:
            profile = SourceProfile.model_validate(
                {
                    **own,
                    "trust": _ordered(held[TRUST_KIND]),
                    "extractors": _ordered(held[REFERENCE_KIND]),
                    "facets": _ordered(held[FACET_KIND]),
                    "blocks": _ordered(held[BLOCK_KIND]),
                    "boilerplate": _ordered(held[BOILERPLATE_KIND]),
                }
            )
        except PydanticValidationError as e:
            # Each entry decoded alone: a refusal of a list read from rows of one kind is of
            # its entries as one list, so it names the kind.
            for key, kind in _LIST_KINDS.items():
                if any(err["loc"][:1] == (key,) for err in e.errors()):
                    at = kind
            raise
    except (ValueError, TypeError, KeyError) as e:  # a pydantic ValidationError is a ValueError
        raise ProfileUnreadable(at, type(e).__name__) from e
    positions = {rule.id: position for position, rule in held[FACET_KIND]}
    return StoredProfile(profile, version, extra, unread, positions, row_version)


def _rule_of(kind: str, value: dict[str, Any]) -> Any:
    """The rule one row of `kind` (of ENTRY_KINDS) holds, its position taken out; None
    for a facet rule of a kind this build does not read."""
    if kind == TRUST_KIND:
        return TrustEntry.model_validate(value)
    if kind == REFERENCE_KIND:
        return json.loads(value["rule"])
    if kind == FACET_KIND:
        return facet_rules.parse_rule(value)
    if kind == BLOCK_KIND:
        return BlockRule.model_validate(value)
    return BoilerplateRule.model_validate(value)


def _ordered[R](held: list[tuple[int, R]]) -> list[R]:
    """Rules read from their rows, in their stored `position` order."""
    return [rule for _, rule in sorted(held, key=lambda pr: pr[0])]

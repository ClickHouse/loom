"""Entity kinds as namespace data, and the records of a kind
(docs/architecture/entity-identity.md#entity-kinds-and-records).

A kind is an accepted `entity_type` ontology row that carries an `EntitySpec`: the
pattern its keys match, its match keys, the attributes that identify a record, the
context a tie between records is broken by, and whether its records are people. A
record (`RecordInput`) holds the kind's declared identity attributes only. Each
match-key value is stored as a keyed hash (`server.core.keyed_hash`), so no plain contact
identifier reaches an entity table: a contact value becomes a person key, any other a
match key and the lookup alias `entity:<kind>/<value>`, the address a mention of that
value names. An entity address is `entity:<kind>/<key>`, built and parsed by
`server.knowledge.domain.addresses`.

Pure: no I/O. `record_input` hashes, so its caller loads the entity hash key first
(`server.memory.app.entity_key.ensure`).
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import combinations
from typing import Any, Final, Protocol

from pydantic import ConfigDict, Field

from server.core.caller_regex import compile_caller_regex
from server.core.errors import ValidationError
from server.core.input_bounds import ClosedModel
from server.core.keyed_hash import (
    contact_keys,
    contact_match_key,
    contains_contact,
    is_keyed,
    match_key,
)
from server.erasure.domain.person_hash import person_hash
from server.knowledge.domain.addresses import (
    ENTITY_KEY_CHARS_MAX,
    ENTITY_SCHEME,
    EntityRef,
    canonical,
    entity_address,
    parse_entity,
)
from server.knowledge.domain.discussion import normalize_name
from server.live.domain.model import NAME_PATTERN, OPERATION_PATTERN
from server.memory.domain.entity_blocking import name_keys

# schemas/migrations/325_entity_records.sql: no record or spec is written until every live
# replica runs it.
ENTITY_RECORDS_MIGRATION: Final = 325
# schemas/migrations/379_entity_pairs.sql: no suggestion or decision on an entity address is
# written until every live replica runs it.
ENTITY_PAIRS_MIGRATION: Final = 379
# schemas/migrations/391_entity_person_erasure.sql: no record of a person kind is written
# until every live replica runs it, and so erases a person's entity rows.
ENTITY_PERSON_MIGRATION: Final = 391
# not a setting: a verified key held by more records is a shared address, not one identity
VERIFIED_HOLDERS_MAX: Final = 8
# The owner of an alias a decision on an entity address writes: `decision:<id>`.
DECISION_OWNER: Final = "decision:"
# A stored record, `(namespace, kind, key)`: the records table's sort key after the org.
RecordRef = tuple[str, str, str]
# What a person erasure finds the person's entity rows by, in SQL; its plan, its deletes and
# the user census bind these texts alone, so the three never drift. A record or pair row
# holding a person key of one of `{contact_keys}`; a record written under `{uid}`; and the
# namespaces a confirmation reaches. The user id branch keeps the records table under the
# rule every user census follows, a row filed under the user's id is theirs, though
# `put_records` files a record under none.
PERSON_KEYS_SQL: Final = "hasAny(person_keys, {contact_keys:Array(String)})"
USER_RECORD_SQL: Final = "user_id = {uid:String}"
REACH_SQL: Final = "namespace IN {reach:Array(String)}"
FIELD_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_FIELD: Final = f"^{FIELD_NAME.pattern}$"
# Each bounds one record's row; the writer checks a built record against them again.
KEY_CHARS_MAX: Final = ENTITY_KEY_CHARS_MAX
NAMES_MAX: Final = 16  # not a setting: bounds one record's row
NAME_CHARS_MAX: Final = 256  # not a setting: bounds one record's row
ALIASES_MAX: Final = 32  # not a setting: bounds one record's row
MATCH_VALUES_MAX: Final = 16  # not a setting: bounds one record's row
ATTRIBUTE_CHARS_MAX: Final = 1_024  # not a setting: bounds one record's row
PARTITION_CHARS_MAX: Final = 128  # not a setting: bounds one record's row
PUT_ROWS_MAX: Final = 50_000  # not a setting: the records one write takes
# The one origin that owns a key: a catalogue's operation or an identity stream.
ORIGIN_RE: Final = re.compile(
    r"(catalog:[A-Za-z0-9_.-]{1,128}/[A-Za-z0-9_.-]{1,128}|stream:[A-Za-z0-9_.-]{1,128})"
)
# A word of a name: a run of letters and digits, every separator and punctuation mark
# splitting. The name scorer, the name keys a record is filed under and the suggestion
# pass's blocking read all split names by it.
NAME_WORD: Final = re.compile(r"[^\W_]+")


class MatchKeySpec(ClosedModel):
    # A field name: lower-case letters, digits and underscores, starting with a letter.
    name: str = Field(pattern=_FIELD)
    # An email-like contact identifier, stored as a person key; a person kind's only.
    contact: bool = False


class TieRule(ClosedModel):
    # A context attribute: among tied records, the one whose value equals the mentioning
    # item's field of that name wins; with no pick, the leads are kept among the records
    # whose value equals it, when any does.
    context: str | None = Field(default=None, pattern=_FIELD)
    # Seconds by which the newest tied record must be newer than every other to win, and
    # the most a lead may be older than the newest; 0 does neither.
    window_s: int = Field(default=0, ge=0, le=86_400)


class LiveBinding(ClosedModel):
    """The approved live operation that reads a record's current state, called with the
    record's key as one parameter. A read carries it as a call to make; only a fetch with
    `fresh` runs it (`server.knowledge.app.entity_fresh`)."""

    # A live source's name in the kind's namespace.
    registration: str = Field(pattern=NAME_PATTERN)
    operation: str = Field(pattern=OPERATION_PATTERN)
    # The operation's parameter the record's key is passed as.
    key_param: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class LiveCall:
    """A record's live binding as a call: the operation of `registration` in the record's
    namespace, with the record's key as its key parameter."""

    registration: str
    operation: str
    params: Mapping[str, str]


def live_call(binding: LiveBinding, key: str) -> LiveCall:
    return LiveCall(binding.registration, binding.operation, {binding.key_param: key})


class EntitySpec(ClosedModel):
    """An entity kind's identity spec: what a record of the kind holds and how it
    matches."""

    model_config = ConfigDict(frozen=True)

    # The RE2 pattern every key of the kind matches in full.
    key_pattern: str = Field(min_length=1, max_length=256)
    # The record fields that hold display names.
    names: list[str] = Field(default_factory=list, max_length=8)
    # The verified keys records are joined by; each value is stored as a keyed hash.
    match_keys: list[MatchKeySpec] = Field(default_factory=list, max_length=8)
    # The attributes a tie between records is broken by.
    context: list[str] = Field(default_factory=list, max_length=4)
    # The other attributes that identify a record; nothing else is stored.
    identity_attributes: list[str] = Field(default_factory=list, max_length=32)
    tie_rule: TieRule = Field(default_factory=TieRule)
    # The lowest name score a suggestion is made at, 0.5 to 1.
    suggest_min_score: float = Field(default=0.8, ge=0.5, le=1.0)
    # The kind's records are people: a person's erasure reaches them.
    person: bool = False
    # The live operation that reads a record's current state; None: none. A register whose
    # spec leaves it out keeps the stored one, and null clears it.
    live: LiveBinding | None = None


@dataclass(frozen=True, slots=True)
class SpecRefusal:
    field: str
    reason: str
    message: str


def validate_spec(spec: EntitySpec) -> list[SpecRefusal]:
    """Every refusal of `spec`, in the order of its fields: a key pattern RE2 refuses, a
    name that is no field name or is declared twice, a contact key stored as an attribute
    too or off a person kind, a tie context not among the context attributes, and a
    person kind with no contact key."""
    out: list[SpecRefusal] = []
    try:
        compile_caller_regex(spec.key_pattern)
    except ValidationError as e:
        out.append(
            SpecRefusal(
                "entity.key_pattern",
                "key_pattern_invalid",
                f"key_pattern is not a valid RE2 pattern: {e.message}",
            )
        )
    seen: set[str] = set()
    stored = set(spec.identity_attributes) | set(spec.context)

    def named(path: str, value: str, *, checked: bool = True) -> None:
        if checked and not FIELD_NAME.fullmatch(value):
            out.append(
                SpecRefusal(
                    path,
                    "field_name_invalid",
                    f"{value} is not a field name ([a-z][a-z0-9_]{{0,31}})",
                )
            )
        elif value in seen:
            out.append(SpecRefusal(path, "duplicate_name", f"{value} is declared twice"))
        seen.add(value)

    for i, n in enumerate(spec.names):
        named(f"entity.names[{i}]", n)
    for i, m in enumerate(spec.match_keys):
        path = f"entity.match_keys[{i}]"
        named(path, m.name, checked=False)  # the model checks the name's form
        if m.contact and m.name in stored:
            out.append(
                SpecRefusal(
                    path,
                    "contact_attribute",
                    f"contact key {m.name} cannot also be stored as an attribute",
                )
            )
        if m.contact and not spec.person:
            out.append(
                SpecRefusal(
                    path,
                    "contact_needs_person_kind",
                    "a contact key is allowed only on a person kind",
                )
            )
    for i, c in enumerate(spec.context):
        named(f"entity.context[{i}]", c)
    for i, a in enumerate(spec.identity_attributes):
        named(f"entity.identity_attributes[{i}]", a)
    context = spec.tie_rule.context
    if context is not None and context not in spec.context:
        out.append(
            SpecRefusal(
                "entity.tie_rule.context",
                "tie_context_undeclared",
                "tie_rule.context must be one of context",
            )
        )
    if spec.person and not any(m.contact for m in spec.match_keys):
        out.append(
            SpecRefusal(
                "entity.person",
                "person_needs_contact_key",
                "a person kind needs a contact match key, so erasure can find its records",
            )
        )
    return out


def stored_spec(raw: str) -> EntitySpec | None:
    """The spec an ontology row stores: None for '' and for one this build cannot read.
    A field a later build added is ignored, in a match key, the tie rule and the live
    binding too."""
    if not raw:
        return None
    try:
        doc = _known(EntitySpec, json.loads(raw))
        if not isinstance(doc, dict):
            return None
        if isinstance(doc.get("match_keys"), list):
            doc["match_keys"] = [_known(MatchKeySpec, m) for m in doc["match_keys"]]
        if "tie_rule" in doc:
            doc["tie_rule"] = _known(TieRule, doc["tie_rule"])
        if "live" in doc:
            doc["live"] = _known(LiveBinding, doc["live"])
        return EntitySpec.model_validate(doc)
    except ValueError:  # broken JSON, or a spec the models refuse
        return None


def _known(model: type[ClosedModel], value: Any) -> Any:
    """`value` with only the fields `model` declares; anything but an object as it is."""
    if not isinstance(value, dict):
        return value
    return {k: v for k, v in value.items() if k in model.model_fields}


def address_of(kind: str, key: str) -> str:
    """`entity:<kind>/<key>`; ValueError for a key no address holds (`contact_in_clear`
    for a contact)."""
    return entity_address(kind, key)


def record_key(kind: str, key: str) -> str | None:
    """`key` as a record of `kind` stores it, its address's own form (a person's
    case-folded); None for one no record can hold."""
    try:
        return address_of(kind, key).removeprefix(f"{ENTITY_SCHEME}{kind}/")
    except ValueError:
        return None


def parse_address(address: str) -> EntityRef | None:
    """The kind and key of an entity address in its canonical form; None for any other
    address, or one no entity address can be."""
    try:
        return parse_entity(canonical(address))
    except ValueError:
        return None


def names_entity_address(value: str | None) -> bool:
    """Whether a name field of an entity decision or history read holds an entity address
    (`entity:` in any case), which those ops decide on or list apart from stored names."""
    return value is not None and value.lstrip()[: len(ENTITY_SCHEME)].lower() == ENTITY_SCHEME


class RecordRefused(ValueError):
    """A record `record_input` does not take: `reason` and the input `field` at fault."""

    def __init__(self, reason: str, field: str) -> None:
        super().__init__(reason)
        self.reason, self.field = reason, field


@dataclass(frozen=True, slots=True)
class RecordInput:
    """One record as it is stored, built by `record_input`. `keep_out_hashes` (the person
    hash of each contact value) and `dropped` are never stored and are not in the digest;
    `lookup_aliases` are asserted as aliases, never stored on the row."""

    key: str
    names: tuple[str, ...] = ()
    name_keys: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    lookup_aliases: tuple[str, ...] = ()
    match_keys: tuple[str, ...] = ()
    person_keys: tuple[str, ...] = ()
    attributes: tuple[tuple[str, str], ...] = ()
    partition: str = ""
    keep_out_hashes: tuple[str, ...] = ()
    dropped: Mapping[str, int] = field(default_factory=dict)


def record_name_keys(name: str) -> list[str]:
    """The keys a record files its name `name` (in `normalize_name` form) under: its
    blocking keys (`entity_blocking.name_keys`) and each of its words (`NAME_WORD`) as a
    part, so a name whose words a comma joins is found by them."""
    keys = [f"{nk.kind}:{nk.key}" for nk in name_keys(name)]
    keys += (f"t:{w}" for w in NAME_WORD.findall(name) if w != name)
    return list(dict.fromkeys(keys))


@functools.lru_cache(maxsize=256)
def _key_matcher(pattern: str) -> Any:
    return compile_caller_regex(pattern)


def record_input(
    org: str,
    kind: str,
    spec: EntitySpec,
    *,
    key: str,
    names: Sequence[str] = (),
    aliases: Sequence[str] = (),
    match_values: Mapping[str, Sequence[str]] | None = None,
    attributes: Mapping[str, str] | None = None,
    partition: str = "",
) -> RecordInput:
    """The record of `kind` that the values give, or RecordRefused. A name, an alias or a
    non-contact match value holding a contact is dropped and counted (`contact`); a
    non-contact match value no address holds keeps its match key but gets no lookup alias
    (`address_invalid`). A contact value is kept only as its person key and match key."""
    k = key.strip()
    if not k or len(k) > KEY_CHARS_MAX:
        raise RecordRefused("key_invalid", "key")
    if contains_contact(k):
        raise RecordRefused("contact_in_clear", "key")
    stored = record_key(kind, k)
    if stored is None:
        raise RecordRefused("key_invalid", "key")
    k, own = stored, address_of(kind, stored)  # as its address holds it
    if _key_matcher(spec.key_pattern).fullmatch(k) is None:
        raise RecordRefused("key_invalid", "key")
    if len(partition) > PARTITION_CHARS_MAX:
        raise RecordRefused("limit", "partition")
    if contains_contact(partition):
        raise RecordRefused("contact_in_clear", "partition")
    dropped: Counter[str] = Counter()
    kept_attributes = _attributes(spec, attributes or {})
    kept_names = _names(names, dropped)
    kept_aliases = _aliases(kind, own, aliases, dropped)
    hashes: list[str] = []
    keys: set[str] = set()
    lookups: set[str] = set()
    declared = {m.name: m for m in spec.match_keys}
    for name, values in (match_values or {}).items():
        m = declared.get(name)
        if m is None:
            raise RecordRefused("match_key_undeclared", f"match_values.{name}")
        if len(values) > MATCH_VALUES_MAX:
            raise RecordRefused("limit", f"match_values.{name}")
        for value in values:
            v = value.strip()
            if not v:
                continue
            if m.contact:
                h = person_hash(org, "email", v)
                hashes.append(h)
                keys.add(contact_match_key(name, h))
                continue
            if contains_contact(v):
                dropped["contact"] += 1
                continue
            keys.add(match_key(org, name, v))
            try:
                alias = address_of(kind, v)
            except ValueError:
                dropped["address_invalid"] += 1
                continue
            if alias != own:
                lookups.add(alias)
    held = tuple(dict.fromkeys(hashes))
    return RecordInput(
        key=k,
        names=kept_names,
        name_keys=tuple(
            dict.fromkeys(k for n in kept_names for k in record_name_keys(normalize_name(n)))
        ),
        aliases=kept_aliases,
        lookup_aliases=tuple(sorted(lookups)),
        match_keys=tuple(sorted(keys)),
        person_keys=tuple(contact_keys(held)),
        attributes=kept_attributes,
        partition=partition,
        keep_out_hashes=held,
        dropped=dict(dropped),
    )


def _attributes(spec: EntitySpec, attributes: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    allowed = set(spec.identity_attributes) | set(spec.context)
    kept: dict[str, str] = {}
    for name, value in attributes.items():
        if name not in allowed:
            raise RecordRefused("attribute_undeclared", f"attributes.{name}")
        if len(value) > ATTRIBUTE_CHARS_MAX:
            raise RecordRefused("limit", f"attributes.{name}")
        if contains_contact(value):
            raise RecordRefused("contact_in_clear", f"attributes.{name}")
        if value:
            kept[name] = value
    return tuple(sorted(kept.items()))


def _names(names: Sequence[str], dropped: Counter[str]) -> tuple[str, ...]:
    if len(names) > NAMES_MAX:
        raise RecordRefused("limit", "names")
    kept: dict[str, None] = {}
    for name in names:
        n = name.strip()
        if len(n) > NAME_CHARS_MAX:
            raise RecordRefused("limit", "names")
        # Its name keys are cut from its NFKC form, which turns a full-width `＠` into `@`.
        if contains_contact(n) or contains_contact(normalize_name(n)):
            dropped["contact"] += 1
        elif n:
            kept[n] = None
    return tuple(kept)


def _aliases(kind: str, own: str, aliases: Sequence[str], dropped: Counter[str]) -> tuple[str, ...]:
    """The declared aliases in canonical form and sorted (their order means nothing, so
    it never moves the digest), the record's own address left out. An entity alias names
    its own kind, so every alias of a record lives in a namespace of the kind, which
    resolution reads."""
    if len(aliases) > ALIASES_MAX:
        raise RecordRefused("limit", "aliases")
    kept: set[str] = set()
    for alias in aliases:
        if contains_contact(alias):
            dropped["contact"] += 1
            continue
        try:
            a = canonical(alias)
        except ValueError:
            raise RecordRefused("alias_invalid", "aliases") from None
        ref = parse_entity(a)
        if ref is not None and ref.kind != kind:
            raise RecordRefused("alias_invalid", "aliases")
        if a != own:
            kept.add(a)
    return tuple(sorted(kept))


def fits_spec(kind: str, spec: EntitySpec, record: RecordInput) -> bool:
    """Whether `spec` and `kind` take `record` in the form `record_input` builds: a key in
    the form its address holds that the key pattern matches in full, the bounds of one
    record's row, attributes of declared names, each match key `<declared name>:<keyed
    hash>`, each person key the hash of one of its contact match keys (a person kind's
    alone, as `validate_spec` holds), aliases in canonical form and of `kind` alone, and
    no contact in any value stored in clear. A writer checks a record against the spec it
    read, which may not be the one the record was built from, and whatever built it: no
    plain contact reaches an entity table, and every address the write builds holds."""
    allowed = set(spec.identity_attributes) | set(spec.context)
    declared = {m.name for m in spec.match_keys}
    contact = {m.name for m in spec.match_keys if m.contact}
    keyed = [mk.partition(":") for mk in record.match_keys]
    own = f"{ENTITY_SCHEME}{kind}/"
    return (
        _is_canonical(own + record.key)
        and _key_matcher(spec.key_pattern).fullmatch(record.key) is not None
        and _bounded(record, len(declared))
        and all(name in allowed for name, _ in record.attributes)
        and all(name in declared and is_keyed(hashed) for name, _, hashed in keyed)
        and set(record.person_keys) <= {hashed for name, _, hashed in keyed if name in contact}
        and all(a.startswith(own) and _is_canonical(a) for a in record.lookup_aliases)
        and all(
            _is_canonical(a) and ((ref := parse_entity(a)) is None or ref.kind == kind)
            for a in record.aliases
        )
        and not any(map(contains_contact, _in_clear(record)))
    )


def _is_canonical(address: str) -> bool:
    """Whether `address` is its own canonical form (an entity address, the one
    `entity_address` builds); False for one `canonical` refuses."""
    try:
        return canonical(address) == address
    except ValueError:
        return False


def _bounded(record: RecordInput, match_names: int) -> bool:
    """Whether `record` keeps the bounds `record_input` holds one record's row to."""
    per_name = Counter(mk.partition(":")[0] for mk in record.match_keys)
    return (
        len(record.partition) <= PARTITION_CHARS_MAX
        and len(record.names) <= NAMES_MAX
        and all(len(n) <= NAME_CHARS_MAX for n in record.names)
        and len(record.aliases) <= ALIASES_MAX
        and max(per_name.values(), default=0) <= MATCH_VALUES_MAX
        and len(record.lookup_aliases) <= MATCH_VALUES_MAX * match_names
        and all(len(value) <= ATTRIBUTE_CHARS_MAX for _, value in record.attributes)
    )


def _in_clear(record: RecordInput) -> Iterator[str]:
    """Every value of `record` a write stores in clear, on its row or an alias row."""
    yield record.key
    yield record.partition
    yield from record.names
    yield from record.name_keys
    yield from record.aliases
    yield from record.lookup_aliases
    for _, value in record.attributes:
        yield value


def digest(record: RecordInput) -> str:
    """The first 16 hex characters of the sha256 of the record's identity content. Its
    lookup aliases count: a value that changes only in case keeps its match key but
    changes its alias's address."""
    content = [
        record.key,
        list(record.names),
        list(record.aliases),
        list(record.lookup_aliases),
        list(record.match_keys),
        [list(a) for a in record.attributes],
        record.partition,
    ]
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class EntityRecord:
    """A stored record as reads see it."""

    namespace: str
    kind: str
    key: str
    origin: str
    partition: str
    names: tuple[str, ...]
    name_keys: tuple[str, ...]
    aliases: tuple[str, ...]
    match_keys: tuple[str, ...]
    attributes: Mapping[str, str]
    state: str
    retired_at: datetime | None
    first_seen: datetime
    last_seen: datetime
    version: int
    person_keys: tuple[str, ...] = ()
    # The writer's class (`server.memory.domain.provenance`): `imported` for a
    # catalogue's records, `external` for an identity stream's; '' on a suggestion
    # pool's read, which leaves it unread.
    source_class: str = ""

    @property
    def address(self) -> str:
        return address_of(self.kind, self.key)

    @property
    def ref(self) -> RecordRef:
        return (self.namespace, self.kind, self.key)


def pair_ends(a: str, b: str) -> tuple[str, str]:
    """The canonical forms of two addresses, the lesser first: a pair has one key
    whichever end it was found from."""
    x, y = canonical(a), canonical(b)
    return (x, y) if x <= y else (y, x)


class HasOrigin(Protocol):
    """A record as `verified_join` judges it: its address and the origin that owns it."""

    @property
    def address(self) -> str: ...

    @property
    def origin(self) -> str: ...


def verified_join(
    holders: Sequence[HasOrigin], differents: Collection[tuple[str, str]] = ()
) -> bool:
    """Whether the holders of one verified key in one namespace and kind are one
    identity: 2 to VERIFIED_HOLDERS_MAX of them, each from a different origin, with no
    `different` decision (a `pair_ends` pair in `differents`) between any two. Holders
    that share an origin make a reused key, and more than the bound a shared address."""
    if not 2 <= len(holders) <= VERIFIED_HOLDERS_MAX:
        return False
    if len({h.origin for h in holders}) < len(holders):
        return False
    return not any(
        pair_ends(a.address, b.address) in differents for a, b in combinations(holders, 2)
    )


@dataclass(frozen=True, slots=True)
class TieOutcome:
    chosen: EntityRecord | None
    # What picked `chosen`: "context:<attribute>" or "recency:<window_s>". With no pick,
    # the rules that removed a candidate from `leads`, comma-separated; None when none did.
    rule: str | None
    # With no pick, the candidates the rule keeps as leads, in candidate order.
    leads: tuple[EntityRecord, ...] = ()


def tie_break(
    candidates: Sequence[EntityRecord], spec: EntitySpec, context: Mapping[str, str]
) -> TieOutcome:
    """The one record a tie rule picks among `candidates`: the only one whose tie
    context attribute equals the mentioning item's, else, among those that equal it (all
    when none does), the newest when it is newer than every other by more than the
    rule's window. With no pick, the leads are those same records less the ones older
    than the newest of them by more than the window: of two or more candidates never
    fewer than two, since one left would be the pick. A window of 0 picks and drops none
    by recency."""
    pool: Sequence[EntityRecord] = candidates
    narrowed: list[str] = []
    attr = spec.tie_rule.context
    if attr is not None and (want := context.get(attr)):
        hits = [c for c in candidates if c.attributes.get(attr) == want]
        if len(hits) == 1:
            return TieOutcome(hits[0], f"context:{attr}")
        if hits:
            if len(hits) < len(candidates):
                narrowed.append(f"context:{attr}")
            pool = hits
    window = spec.tie_rule.window_s
    if window > 0 and len(pool) > 1:
        top = max(c.last_seen for c in pool)
        near = [c for c in pool if (top - c.last_seen).total_seconds() <= window]
        if len(near) == 1:
            return TieOutcome(near[0], f"recency:{window}")
        if len(near) < len(pool):
            narrowed.append(f"recency:{window}")
        pool = near
    return TieOutcome(None, ",".join(narrowed) or None, tuple(pool))

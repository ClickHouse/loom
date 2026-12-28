"""A tracker binding over Loom's own store: the record contract's tables projected from
the documents, facets and strong links of the namespaces a binding reads.

A binding with `store: loom` names no ClickHouse database. Its `store_spec` says which
namespaces it reads (`read_namespaces`), which source kind's documents are its issues and
change requests and at which address each lives (`kinds`), which facet field holds each
item column (`columns`), which link relation holds each edge type (`relations`) and which
derived tables it builds from item facets or from the links of items to nodes no item is
stored at, such as a code host's boards (`tables`). The readers' statements name the
logical tables under `LOOM_STORE_DB`; `rewrite` replaces each with its projection, an
empty stub for a table the spec does not project, and fails closed on any reference left.

Every value a projection compares with is a bound parameter: the caller's readable
namespaces and their label condition (`ReadScope`, built per request), the facet fields,
relation names, address prefixes and patterns. A projection's text depends only on the
spec, the scope's shape, the columns a statement reads and the shape of its bound, and is
cached by them. An item's id is `item_id(family, <host document id>)`, the document's
address when the host gave none, so a moved item keeps its id and the edges projection's
ends equal the items' ids.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import operator
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from typing import Any, Final, Self

from pydantic import Field, ValidationError, field_validator, model_validator

from server.core import naming
from server.core.input_bounds import ClosedModel
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import kinds as source_kinds
from server.knowledge.domain.addresses import canonical, parse_entity
from server.knowledge.domain.kinds import github_boards
from server.tracker.domain import item_ids
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.contract import (
    CONTRACT_RELATIONS,
    ContractReport,
    concrete_type,
    default_expr,
)
from server.tracker.domain.mapping import MappingError, stub_sql
from server.tracker.domain.scope import ITEM_TABLES, RESTRICTED_ONLY, ReadScope

# The database the readers' statements name for a binding on Loom's store; never a real one.
LOOM_STORE_DB: Final = "loom_store"
# The schema version a replica reads such a binding from: `tracker.source.add` writes one
# only once every live process runs it (`machines.fleet_at`).
TRACKER_STORE_MIGRATION: Final = 400
# The schema version of the first build that reads a link table (`explode_links`): a spec
# with one is written only once every live process runs it, as an earlier build reads such
# a spec as one that does not parse.
LINK_TABLES_MIGRATION: Final = 500

Family = item_ids.Family
FIELD: Final = r"^[a-z][a-z0-9_.-]{0,63}$"  # a facet field or link relation name
COLUMN: Final = r"^[a-z][a-z0-9_]{0,63}$"
# A derived table's column source. A link attribute is a relation's attribute name, or a
# member of one of its families, `<family>.<key>`, whose key keeps its case.
SOURCE: Final = (
    r"^(facet:[a-z][a-z0-9_.-]{0,63}|item:[a-z_]{1,64}|explode|target"
    r"|link:[a-z][a-z0-9_]{0,63}(\.[A-Za-z0-9_-]{1,128})?)(\|(upper|lower))?$"
)
# not a setting: the targets one link table names, and a target's value in characters
TARGETS_MAX: Final = 256
TARGET_VALUE_CHARS: Final = 128
# The item columns a projection derives from the document itself, never from a facet.
CORE_COLUMNS: Final = frozenset(
    {
        "id",
        "source_id",
        "number",
        "pr_number",
        "url",
        "title",
        "body",
        "author",
        "is_private",
        "created_at",
        "updated_at",
    }
)
FACET_FAMILIES: Final = frozenset({"String", "Array(String)", "UInt", "Int", "Float", "DateTime"})
ITEM_TABLE: Final[Mapping[Family, str]] = {"issue": "github_issues", "change": "github_prs"}
# The edge type of each family's items, as an external source's edges name them.
EDGE_TYPE: Final[Mapping[Family, str]] = item_ids.LEGACY_KIND
# The tables a spec may derive from one family's item facets: not an item table, no
# restricted-only table, and none of the tables named below.
DERIVABLE: Final = (
    frozenset(COLUMNS_READ)
    - ITEM_TABLES
    - RESTRICTED_ONLY
    - {
        # the links between items, and from a document to the instances it names, each
        # read by the ids of rows already admitted
        "edges",
        "rel_instance_mentions",
        # the moved items' table: Loom's aliases answer moves
        "item_aliases",
        # issues, incidents and escalations in one view, not one family's items
        "qa_bugs",
        # the private build history a restricted namespace reads for `version_history`
        "version_history_private",
    }
)
# Refs one bound read renders into addresses: `SourceBase._rows` reads a larger refs bound
# in parts of this size.
# not a setting: it bounds one statement's parameters
BOUND_REFS_MAX: Final = 512
# The refusal of a binding on Loom's store sent without the namespaces it reads.
NEEDS_READ_NAMESPACES: Final = (
    "store loom reads the documents of the namespaces in store_spec.read_namespaces; send at "
    'least that field, for example store_spec:=\'{"read_namespaces":["team"]}\'; kinds, '
    "columns and relations default to the github kind's"
)
_PLACEHOLDERS: Final = ("{container}", "{number}")
_LITERAL_RE: Final = re.compile(r"[A-Za-z0-9:/._~-]*")
_SCHEME_RE: Final = re.compile(r"^[a-z][a-z0-9+.-]*://")


class FamilySpec(ClosedModel):
    """A family's items: the source kind whose documents they are, and their address template."""

    kind: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,31}$", description="The source kind that writes them."
    )
    address: str = Field(
        min_length=8,
        max_length=256,
        description="The address template, e.g. github://{container}/issues/{number}.",
    )

    @field_validator("address")
    @classmethod
    def _template(cls, v: str) -> str:
        if any(v.count(p) != 1 for p in _PLACEHOLDERS):
            raise ValueError("names {container} and {number} once each")
        if not v.endswith("{number}"):
            raise ValueError("ends with {number}")
        if not _SCHEME_RE.match(v):
            raise ValueError("starts with a scheme, as <scheme>://")
        literal = v.replace("{container}", "/").replace("{number}", "/")
        if not _LITERAL_RE.fullmatch(literal):
            raise ValueError("holds only letters, digits and : / . _ ~ - beside its placeholders")
        return v


class DerivedTable(ClosedModel):
    """A contract table built from one family's items, a row per item, facet value or link.

    With `explode`, an item gives one row per value of that facet. With `explode_links`, it
    gives one row per strong link of that relation from the item to one of `targets`, each
    a node no item is stored at (`_node`); `target` reads the value `targets` names for the
    link's target, and `link:<attribute>` an attribute of the link. Both are left out of
    the stored spec when unset, so a build that reads no link table reads every spec that
    has none."""

    family: Family = Field(description="The family whose items the rows come from.")
    explode: str | None = Field(
        None, pattern=FIELD, description="A facet field: one row per value of it."
    )
    explode_links: str | None = Field(
        None,
        pattern=FIELD,
        exclude_if=operator.not_,
        description="A link relation: one row per strong link of it from an item to one of "
        "targets.",
    )
    targets: dict[str, str] = Field(
        default_factory=dict,
        max_length=TARGETS_MAX,
        fail_fast=True,
        exclude_if=operator.not_,
        description="With explode_links, link target -> the value the target source reads "
        "for it, e.g. a board's address github://<owner>/projects/<n> -> its release version.",
    )
    columns: dict[str, str] = Field(
        default_factory=dict,
        max_length=32,
        fail_fast=True,
        description="Contract column -> facet:<field>, item:<column>, explode, target or "
        "link:<attribute>, each optionally followed by |upper or |lower.",
    )

    @field_validator("targets")
    @classmethod
    def _targets(cls, v: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for address, value in v.items():
            node = _node(address)
            if node is None:
                raise ValueError(f"{address!r} is not the address of a board or an entity")
            if node in out:
                raise ValueError(f"{address!r} names a target named before it")
            if not value.strip() or len(value) > TARGET_VALUE_CHARS:
                raise ValueError(f"{address!r}: a value of 1 to {TARGET_VALUE_CHARS} characters")
            out[node] = value
        return out


def _node(address: str) -> str | None:
    """`address` as a link stores it, when it names a node no item is stored at, which a
    link read keeps whenever it reads the link's owner: an entity, or a code host's board,
    its owner lower-cased (`github_boards.board_address`). None for any other address."""
    with contextlib.suppress(ValueError):
        stored = canonical(address)
        if parse_entity(stored) is not None:
            return stored
        if (board := github_boards.board_at(stored)) is not None:
            return github_boards.board_address(
                github_boards.BoardId(board.owner.lower(), board.number)
            )
    return None


def _base(source: str) -> str:
    """A column source without its case suffix."""
    return source.split("|", 1)[0]


def _linked(source: str) -> bool:
    """Whether a column source reads a link: `target` or `link:<attribute>`."""
    base = _base(source)
    return base == "target" or base.startswith("link:")


class StoreSpec(ClosedModel):
    """What a tracker binding on Loom's store reads; only `read_namespaces` is required.

    The rest defaults to the github kind's issues and change requests, their state, merge
    time and base branch facets, and links named as the contract's relations. A spec is a
    value: nothing changes one in place (`filled` builds a new one), so its stored text is
    rendered once, and a copy (`model_copy`) renders its own."""

    read_namespaces: list[str] = Field(
        ..., min_length=1, max_length=1000, description="The namespaces whose documents it reads."
    )
    kinds: dict[Family, FamilySpec] | None = Field(
        default=None,
        min_length=1,
        max_length=2,
        fail_fast=True,
        description="Per family (issue, change): kind and address template.",
    )
    columns: dict[str, str] | None = Field(
        default=None,
        max_length=64,
        fail_fast=True,
        description="Item column -> the facet field that holds it.",
    )
    relations: dict[str, str] | None = Field(
        default=None,
        max_length=32,
        fail_fast=True,
        description="Edge type -> the link relation that holds it.",
    )
    tables: dict[str, DerivedTable] = Field(
        default_factory=dict,
        max_length=8,
        fail_fast=True,
        description="Derived tables by contract name.",
    )

    @field_validator("read_namespaces")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        # a mirror's and a code store's names fit the namespace alphabet, and a derived
        # shadow's passes too: the handler names why none can be a read namespace
        names = [str(n).strip() for n in v]
        for n in names:
            if (
                not n
                or len(n) > naming.NAMESPACE_MAX_LEN
                or not (naming.fits_namespace(n) or naming.is_shadow(n))
            ):
                raise ValueError(f"{n!r} is not a namespace name")
        if len(set(names)) != len(names):
            raise ValueError("names a namespace twice")
        return names

    @field_validator("columns")
    @classmethod
    def _columns(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        for col, fld in (v or {}).items():
            family = _item_family(col)
            if family is None or col in CORE_COLUMNS:
                raise ValueError(f"{col!r} is not an item column a facet can hold")
            if family not in FACET_FAMILIES:
                raise ValueError(f"{col!r} is of type {family}, which no facet holds")
            if not re.fullmatch(FIELD, fld):
                raise ValueError(f"{col!r}: {fld!r} is not a facet field name")
        return v

    @field_validator("relations")
    @classmethod
    def _relations(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        # a link reads back as one edge type, so two types of one relation would leave one
        # of them with no edges
        types_of: dict[str, str] = {}
        for rel, name in (v or {}).items():
            if not re.fullmatch(COLUMN, rel) or not re.fullmatch(FIELD, name):
                raise ValueError(f"{rel!r}: {name!r} is not an edge type and a relation name")
            if name in types_of:
                raise ValueError(f"{types_of[name]!r} and {rel!r} both read relation {name!r}")
            types_of[name] = rel
        return v

    @model_validator(mode="after")
    def _tables(self) -> StoreSpec:
        for name, table in self.tables.items():
            if name not in DERIVABLE:
                raise ValueError(f"tables.{name}: not a table a spec derives")
            if self.kinds is not None and table.family not in self.kinds:
                raise ValueError(f"tables.{name}: the spec reads no {table.family} items")
            _check_table(name, table)
        return self

    @cached_property
    def stored(self) -> str:
        """The spec as the registry row stores it: canonical JSON, which keys its report
        and its projections."""
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """The copy pydantic makes, less the stored text it copies with the fields: an
        `update` would leave the copy keyed by its original's text."""
        copied = super().model_copy(update=update, deep=deep)
        copied.__dict__.pop("stored", None)
        return copied


def _check_table(name: str, table: DerivedTable) -> None:
    """Refuse a derived table whose columns read no source of its own: a column of another
    table, a source outside the form, an item column its family lacks, or a source that
    reads what the table does not explode, or the other way round."""
    have = COLUMNS_READ[name]
    for col, source in table.columns.items():
        if col not in have:
            raise ValueError(f"tables.{name}.{col}: not a column of {name}")
        if not re.fullmatch(SOURCE, source):
            raise ValueError(f"tables.{name}.{col}: {source!r} is not a source")
        base = _base(source)
        if base.startswith("item:"):
            item = base.removeprefix("item:")
            if item != "container" and item not in COLUMNS_READ[ITEM_TABLE[table.family]]:
                raise ValueError(f"tables.{name}.{col}: {item!r} is not an item column")
    sources = list(table.columns.values())
    explodes = any(_base(s) == "explode" for s in sources)
    if explodes != (table.explode is not None):
        raise ValueError(f"tables.{name}: explode needs an explode source and vice versa")
    if any(_linked(s) for s in sources) != (table.explode_links is not None):
        raise ValueError(
            f"tables.{name}: explode_links needs a target or link source and vice versa"
        )
    if table.explode is not None and table.explode_links is not None:
        raise ValueError(f"tables.{name}: one row per facet value or per link, not both")
    if bool(table.targets) != (table.explode_links is not None):
        raise ValueError(f"tables.{name}: explode_links needs targets and vice versa")


def link_attributes(table: DerivedTable) -> tuple[str, ...]:
    """The link attributes a table's columns read, sorted: each one `tracker.source.add`
    checks a read namespace's registry declares for its relation."""
    bases = (_base(s) for s in table.columns.values())
    return tuple(sorted({b.removeprefix("link:") for b in bases if b.startswith("link:")}))


def reads_links(spec: StoreSpec) -> bool:
    """Whether a table of `spec` is a link table, which only a build from
    `LINK_TABLES_MIGRATION` on reads."""
    return any(t.explode_links is not None for t in spec.tables.values())


def _item_family(column: str) -> str | None:
    """The contract type of an item column in either item table; None for no such column."""
    for table in ITEM_TABLE.values():
        if column in COLUMNS_READ[table]:
            return COLUMNS_READ[table][column]
    return None


# The defaults of the code-host kind: a caller names only the read namespaces. There is
# no default derived table: the kind writes no release facets, and which of its boards
# holds which release is the admin's to name (`DerivedTable.targets`).
GITHUB_FAMILIES: Final[Mapping[Family, FamilySpec]] = {
    "issue": FamilySpec(kind="github", address="github://{container}/issues/{number}"),
    "change": FamilySpec(kind="github", address="github://{container}/pull/{number}"),
}
GITHUB_COLUMNS: Final[Mapping[str, str]] = {
    "state": "state",
    "merged_at": "merged_at",
    "base_branch": "base_ref",
}


def filled(spec: StoreSpec) -> StoreSpec:
    """`spec` with its defaults written out: the github families for no `kinds`, the github
    columns for no `columns` when every family is of the github kind (else none), and the
    contract's relations under their own names for no `relations`. An explicit empty map is
    kept. A binding stores the filled spec, so every reader sees one with all three set."""
    kinds = dict(spec.kinds) if spec.kinds is not None else dict(GITHUB_FAMILIES)
    columns = spec.columns
    if columns is None:
        github = all(f.kind == "github" for f in kinds.values())
        columns = dict(GITHUB_COLUMNS) if github else {}
    relations = spec.relations
    if relations is None:
        relations = {r: r for r in CONTRACT_RELATIONS}
    return StoreSpec.model_validate(
        {**spec.model_dump(), "kinds": kinds, "columns": columns, "relations": relations}
    )


def default_spec(read_namespaces: Sequence[str]) -> StoreSpec:
    """The filled spec of a binding that names only its read namespaces."""
    return filled(StoreSpec(read_namespaces=list(read_namespaces)))


def spec_digest(spec: StoreSpec) -> str:
    return hashlib.sha256(spec.stored.encode()).hexdigest()[:16]


@lru_cache(maxsize=256)
def parse_spec(raw: str) -> StoreSpec | None:
    """The stored spec, filled; None for '' or a value that does not parse."""
    if not raw:
        return None
    try:
        return filled(StoreSpec.model_validate_json(raw))
    except ValidationError:
        return None


def address_regex(template: str) -> str:
    """The RE2 pattern of a template's addresses: the container and the number captured."""
    head, _, _ = template.partition("{number}")
    before, _, after = head.partition("{container}")
    return f"^{re.escape(before)}(.+){re.escape(after)}([0-9]+)$"


def _lower_cases(kind: str) -> bool:
    """Whether the source kind spells a container lower-cased in its item addresses."""
    found = source_kinds.spec(kind)
    return found is not None and found.numbered is not None and found.numbered.lower_cased


def lower_cases(spec: StoreSpec | None) -> bool:
    """Whether `spec`'s addresses spell containers lower-cased: every family's kind does."""
    families = (spec.kinds or {}).values() if spec is not None else ()
    return bool(families) and all(_lower_cases(fs.kind) for fs in families)


def spelled(spec: StoreSpec | None, text: str) -> str:
    """`text`, a container or a ref (`container#number`), as `spec`'s addresses spell it:
    lower-cased when its kinds lower-case containers (`lower_cases`), else as given."""
    return text.lower() if lower_cases(spec) else text


def address_prefixes(template: str, containers: Sequence[str]) -> tuple[str, ...]:
    """The address prefix of each container's items: what the primary key prunes by."""
    head = template.partition("{number}")[0]
    return tuple(head.replace("{container}", c) for c in containers)


def address_of(template: str, ref: str) -> str | None:
    """The address `ref` (`container#number`) names under `template`; None for no ref."""
    container, _, number = ref.partition("#")
    if not container or not number.isdigit():
        return None
    return template.replace("{container}", container).replace("{number}", str(int(number)))


def ref_of_address(spec: StoreSpec, address: str) -> tuple[Family, str] | None:
    """The family and ref (`container#number`) of an item address the spec's templates
    name; None for any other address."""
    for family, fs in (spec.kinds or {}).items():
        m = re.fullmatch(address_regex(fs.address), address)
        if m is not None:
            return family, f"{m.group(1)}#{int(m.group(2))}"
    return None


def read_params(spec: StoreSpec, prefixes: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """The bound values every projection of `spec` names but the caller's own: each
    family's address prefixes and pattern, each facet field, the relation arrays, and
    each link table's relation, targets and their values, and each link attribute."""
    out: dict[str, Any] = {}
    for family, fs in (spec.kinds or {}).items():
        out[f"lg_{family}_re"] = address_regex(fs.address)
        for i, p in enumerate(prefixes.get(family, ())):
            out[f"lg_{family}_p{i}"] = p
    for i, fld in enumerate(_facet_fields(spec)):
        out[f"lg_f{i}"] = fld
    relations = spec.relations or {}
    out["lg_rel_types"] = sorted(relations)
    out["lg_rel_names"] = [relations[r] for r in sorted(relations)]
    for name, t in spec.tables.items():
        if t.explode_links is not None:
            out[f"lg_{name}_rel"] = t.explode_links
            out[f"lg_{name}_tk"] = sorted(t.targets)
            out[f"lg_{name}_tv"] = [t.targets[k] for k in sorted(t.targets)]
    for i, attribute in enumerate(_link_attributes(spec)):
        out[f"lg_a{i}"] = attribute
    return out


# --- the report ---------------------------------------------------------------------


def _mapped_tables(spec: StoreSpec) -> list[str]:
    families = spec.kinds or {}
    return sorted({*(ITEM_TABLE[f] for f in families), "edges", *spec.tables})


def _item_columns(spec: StoreSpec, table: str) -> dict[str, str]:
    """`table`'s item columns that a facet holds: column -> facet field."""
    return {c: f for c, f in (spec.columns or {}).items() if c in COLUMNS_READ[table]}


def _held(spec: StoreSpec, table: str) -> set[str]:
    """The columns of a mapped `table` the projection holds real data for."""
    if table == "edges":
        return set(COLUMNS_READ["edges"])
    if table in ITEM_TABLES:
        cols = _item_columns(spec, table)
        held = {c for c in COLUMNS_READ[table] if c in CORE_COLUMNS} | set(cols)
        if table == "github_prs" and "state" in cols:
            held.add("is_merged")
        return held
    return set(spec.tables[table].columns)


def report(spec: StoreSpec) -> ContractReport:
    """The contract report of a binding on Loom's store: what it provides and which
    columns it holds, for `provides`, `has_column` and the templates' readiness. Its
    projections are rendered per request (`rewrite`), never through this report."""
    return _report(spec.stored)


def report_for(spec: StoreSpec, source: str, *, checked_at: float = 0.0) -> ContractReport:
    """`report(spec)` as the binding `source`'s, checked at `checked_at` (a monotonic time)."""
    return replace(report(spec), source=source, checked_at=checked_at)


@lru_cache(maxsize=256)
def _report(raw: str) -> ContractReport:
    spec = StoreSpec.model_validate_json(raw)
    mapped = _mapped_tables(spec)
    placeholder = {t: (f"(SELECT * FROM {LOOM_STORE_DB}.__{t})",) * 2 for t in mapped}
    defaulted = {}
    for t in mapped:
        held = _held(spec, t)
        missing = [c for c in COLUMNS_READ[t] if c not in held]
        if missing:
            defaulted[t] = missing
    return ContractReport(
        source="",
        database=LOOM_STORE_DB,
        ok=True,
        mode="loom",
        mapped=placeholder,
        stubbed=sorted(set(COLUMNS_READ) - set(mapped)),
        mapping_defaulted=defaulted,
        checked_at=time.monotonic(),
    )


# --- bound reads ---------------------------------------------------------------------


@dataclass(frozen=True)
class ItemBound:
    """What a reader's statement selects items by: refs (`container#number`), or one
    contract column's values (a list read by one facet). The external store ignores it."""

    refs: tuple[str, ...] = ()
    facet: tuple[str, tuple[str, ...]] | None = None

    @property
    def shape(self) -> str:
        if self.refs:
            return "refs"
        if self.facet is not None:
            return f"facet:{self.facet[0]}"
        return ""


def _bound_field(spec: StoreSpec, table: str, column: str) -> str | None:
    """The facet field a bound on `table.column` reads by; None for a column no facet
    holds as it is: a typed or case-changed value compares other than its stored text."""
    if COLUMNS_READ[table].get(column) not in {"String", "Array(String)"}:
        return None
    if table in ITEM_TABLES:
        return _item_columns(spec, table).get(column)
    derived = spec.tables.get(table)
    if derived is None:
        return None
    base, _, case = derived.columns.get(column, "").partition("|")
    if case:
        return None
    if base == "explode":
        return derived.explode
    if base.startswith("facet:"):
        return base.removeprefix("facet:")
    return None


# --- rendering -----------------------------------------------------------------------

_TABLE_RE: Final = r"(?<![\w.]){db}\.{table}\b(\s+FINAL\b)?"


def referenced(sql: str, table: str) -> frozenset[str]:
    """`table`'s logical columns `sql` names anywhere, qualified or not; every column when
    it holds `*`. Reading a column too many is safe; one too few fails the read."""
    cols = COLUMNS_READ[table]
    if "*" in re.sub(r"count\(\s*\*\s*\)", "", sql):
        return frozenset(cols)
    return frozenset(c for c in cols if re.search(rf"(?<!\w){re.escape(c)}(?!\w)", sql))


def _facet_fields(spec: StoreSpec) -> tuple[str, ...]:
    """Every facet field the spec reads, sorted: `lg_f<i>` binds the i-th."""
    fields = set((spec.columns or {}).values())
    for t in spec.tables.values():
        if t.explode:
            fields.add(t.explode)
        for source in t.columns.values():
            base = source.split("|", 1)[0]
            if base.startswith("facet:"):
                fields.add(base.removeprefix("facet:"))
    return tuple(sorted(fields))


def _field_param(spec: StoreSpec, fld: str) -> str:
    return f"{{lg_f{_facet_fields(spec).index(fld)}:String}}"


def _link_attributes(spec: StoreSpec) -> tuple[str, ...]:
    """Every link attribute the spec's link tables read, sorted: `lg_a<i>` binds the i-th."""
    return tuple(sorted({a for t in spec.tables.values() for a in link_attributes(t)}))


def _of_field(spec: StoreSpec, fld: str) -> str:
    """The condition that selects facet field `fld`'s rows."""
    return f"field = {_field_param(spec, fld)}"


def _aggregate(family: str, rows: str) -> str:
    """An item's facet rows that the condition `rows` selects, as one contract family."""
    number = (
        "maxIf(if(value_type IN ('number', 'boolean', 'duration'), value_number,"
        f" toFloat64OrZero(value)), {rows})"
    )
    return {
        "String": f"minIf(value, {rows})",
        "Array(String)": f"arraySort(groupUniqArrayIf(value, {rows}))",
        "UInt": f"toUInt64({number})",
        "Int": f"toInt64({number})",
        "Float": number,
        "DateTime": "toDateTime64(maxIf(if(value_type = 'datetime', value_time,"
        f" parseDateTime64BestEffortOrZero(value, 3, 'UTC')), {rows}), 3)",
    }[family]


def _one_value(v: str, family: str) -> str:
    """One facet value's text `v` as a contract family."""
    number = f"if({v} = 'true', 1, toFloat64OrZero({v}))"
    return {
        "String": v,
        "Array(String)": f"[{v}]",
        "UInt": f"toUInt64({number})",
        "Int": f"toInt64({number})",
        "Float": number,
        "DateTime": f"parseDateTime64BestEffortOrZero({v}, 3, 'UTC')",
    }.get(family, default_expr(family))


def _of_values(a: str, family: str) -> str:
    """A facet's values `a` (an `Array(String)`) as a contract family."""
    if family == "Array(String)":
        return f"arraySort({a})"
    if family == "String":
        return f"if(empty({a}), '', arraySort({a})[1])"
    if family not in {"DateTime", "UInt", "Int", "Float"}:
        return default_expr(family)
    empty = "toDateTime64(0, 3, 'UTC')" if family == "DateTime" else default_expr(family)
    return f"if(empty({a}), {empty}, arrayMax(arrayMap(x -> {_one_value('x', family)}, {a})))"


@dataclass(frozen=True)
class _Bound:
    """A bound as one projection renders it: the filter of its item reads, and the table
    its facet reads take. An unbound read takes each field's rows whole from the
    field-keyed table; a bound one takes its items' rows from the item-keyed one, whose
    key prunes by address where the field-keyed table would read the field's every row."""

    items: str = ""
    facets: str = "loom.document_facets"


def _family_of(spec: StoreSpec, table: str) -> Family:
    """The family whose items a mapped item or derived table reads."""
    if table in ITEM_TABLES:
        return "issue" if table == "github_issues" else "change"
    return spec.tables[table].family


def _render_bound(spec: StoreSpec, table: str, bound: ItemBound | None) -> _Bound:
    if bound is None:
        return _Bound()
    if bound.refs:
        family = _family_of(spec, table)
        return _Bound(
            f" AND source_uri IN {{lg_{family}_bound:Array(String)}}", "loom.document_facet_items"
        )
    if bound.facet is not None and _bound_field(spec, table, bound.facet[0]) is not None:
        # the items holding one of the values: a read of the field-keyed table's key prefix
        driving = (
            "SELECT namespace, source_uri FROM loom.document_facets FINAL"
            " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
            " AND field = {lg_bf:String} AND value IN {lg_bv:Array(String)} AND removed = 0"
        )
        return _Bound(f" AND (namespace, source_uri) IN ({driving})", "loom.document_facet_items")
    return _Bound()


# The document columns each item column reads.
_DOC_COLUMNS: Final[Mapping[str, tuple[str, ...]]] = {
    "id": ("host_document_id",),
    "url": ("source_link",),
    "title": ("title",),
    "body": ("content", "hidden_json"),
    "author": ("metadata",),
    "created_at": ("host_created_at",),
    "updated_at": ("dated_at",),
}


def _documents(family: Family, scope: ReadScope, wanted: Sequence[str], bound: _Bound) -> str:
    """The inner read of a family's item documents the caller may read: the namespace's
    containers' address ranges, the label condition, live and not access-listed rows."""
    doc_cols = ["namespace", "source_uri"]
    for col in wanted:
        doc_cols.extend(c for c in _DOC_COLUMNS.get(col, ()) if c not in doc_cols)
    prefixes = " OR ".join(
        f"startsWith(source_uri, {{lg_{family}_p{i}:String}})"
        for i in range(len(scope.prefixes.get(family, ())))
    )
    return (
        f"SELECT {', '.join(doc_cols)}, extractGroups(source_uri, {{lg_{family}_re:String}}) AS g,"
        " g[1] AS ctr, toUInt64OrZero(g[2]) AS num"
        " FROM loom.documents FINAL"
        f" WHERE org = {{lg_org:String}} AND {scope.label_sql}"
        " AND superseded_at IS NULL AND empty(access_keys)"
        f" AND ({prefixes or '0'}) AND match(source_uri, {{lg_{family}_re:String}})"
        f"{bound.items}"
    )


def _core(family: Family, col: str) -> str | None:
    """A core item column's expression over the document read `d`."""
    key = "if(d.host_document_id != '', d.host_document_id, d.source_uri)"
    return {
        "id": item_ids.item_id_sql(family, key),
        "source_id": "concat(d.ctr, '#', toString(d.num))",
        "number": "d.num",
        "pr_number": "d.num",
        "url": "d.source_link",
        "title": (
            "if(startsWith(d.title, concat('#', toString(d.num), ' ')),"
            " substringUTF8(d.title, lengthUTF8(toString(d.num)) + 3), d.title)"
        ),
        "body": "if(d.hidden_json IN ('', '[]'), d.content, '')",
        "author": "JSONExtractString(d.metadata, 'source_author')",
        "is_private": "toUInt64(has({lg_restricted:Array(String)}, d.namespace))",
        "created_at": "toDateTime64(d.host_created_at, 3)",
        "updated_at": "toDateTime64(d.dated_at, 3)",
    }.get(col)


def _facet_join(spec: StoreSpec, fields: set[str], values: Sequence[str], bound: _Bound) -> str:
    """The `fields`' rows of each item, aggregated into `values` (each `<aggregate> AS
    <name>`), as a left join `fv` of `d`: one read of every field the projection takes."""
    if not fields:
        return ""
    listed = ", ".join(_field_param(spec, f) for f in sorted(fields))
    return (
        f" LEFT JOIN (SELECT namespace, source_uri, {', '.join(values)} FROM {bound.facets} FINAL"
        " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
        f" AND field IN ({listed}) AND removed = 0{bound.items}"
        " GROUP BY namespace, source_uri) AS fv"
        " ON fv.namespace = d.namespace AND fv.source_uri = d.source_uri"
    )


def _item_projection(
    spec: StoreSpec,
    scope: ReadScope,
    family: Family,
    cols: frozenset[str],
    bound: _Bound,
    *,
    extra: Sequence[str] = (),
    keyed: bool = False,
) -> str:
    """A family's item table: the referenced columns only, each mapped facet column from
    its facet, each other one at its contract default. `extra` are facet fields read whole,
    each as `x_<i>`, an `Array(String)` of its values (a derived table's sources). A
    column's facet tells "no value" (`p_<column>`) from a value that is a zero. `keyed`
    adds each item's namespace and address (`k_ns`, `k_uri`), which a link table joins
    its links on."""
    table = ITEM_TABLE[family]
    facets = _item_columns(spec, table)
    have = COLUMNS_READ[table]
    select: list[str] = []
    fields: set[str] = set()
    values: list[str] = []
    for col, fam in have.items():
        if col not in cols:
            continue
        expr = _core(family, col)
        if expr is None and col in facets:
            rows = _of_field(spec, facets[col])
            fields.add(facets[col])
            values += [f"countIf({rows}) > 0 AS p_{col}", f"{_aggregate(fam, rows)} AS v_{col}"]
            expr = f"if(fv.p_{col}, fv.v_{col}, {default_expr(fam)})"
        if expr is None and table == "github_prs" and col == "is_merged" and "state" in facets:
            fields.add(facets["state"])
            values.append(f"minIf(value, {_of_field(spec, facets['state'])}) AS v_{col}")
            expr = f"toUInt64(fv.v_{col} = 'merged')"
        select.append(f"{expr or default_expr(fam)} AS `{col}`")
    for fld in extra:
        i = _facet_fields(spec).index(fld)
        fields.add(fld)
        values.append(f"groupUniqArrayIf(value, {_of_field(spec, fld)}) AS x_{i}")
        select.append(f"fv.x_{i} AS `x_{i}`")
    if keyed:
        select += ["d.namespace AS `k_ns`", "d.source_uri AS `k_uri`"]
    if not select:
        select.append("d.num AS `number`")
    return (
        f"(SELECT {', '.join(select)} FROM ({_documents(family, scope, sorted(cols), bound)}) AS d"
        f"{_facet_join(spec, fields, values, bound)})"
    )


def _derived_projection(
    spec: StoreSpec, scope: ReadScope, table: str, cols: frozenset[str], bound: _Bound
) -> str:
    derived = spec.tables[table]
    have = COLUMNS_READ[table]
    item_cols: set[str] = set()
    fields: list[str] = []
    select: list[str] = []
    for col, fam in have.items():
        if col not in cols:
            continue
        source = derived.columns.get(col)
        if source is None:
            select.append(f"{default_expr(fam)} AS `{col}`")
            continue
        base, _, case = source.partition("|")
        if base == "explode":
            value = _one_value("ev", fam)
        elif base == "target":
            targets = f"{{lg_{table}_tk:Array(String)}}, {{lg_{table}_tv:Array(String)}}"
            value = _one_value(f"transform(lk.to_address, {targets}, '')", fam)
        elif base.startswith("link:"):
            i = _link_attributes(spec).index(base.removeprefix("link:"))
            value = _one_value(f"lk.attributes[{{lg_a{i}:String}}]", fam)
        elif base == "item:container":
            item_cols.add("source_id")
            value = "splitByChar('#', it.source_id)[1]"
        elif base.startswith("item:"):
            item_cols.add(base.removeprefix("item:"))
            value = f"it.{base.removeprefix('item:')}"
        else:
            fld = base.removeprefix("facet:")
            fields.append(fld)
            value = _of_values(f"it.x_{_facet_fields(spec).index(fld)}", fam)
        if case:
            value = f"{case}UTF8({value})"
        select.append(f"CAST({value} AS {concrete_type(fam)}) AS `{col}`")
    explode = ""
    if derived.explode is not None and any(_base(s) == "explode" for s in derived.columns.values()):
        fields.append(derived.explode)
        explode = f" ARRAY JOIN it.x_{_facet_fields(spec).index(derived.explode)} AS ev"
    if derived.explode_links is not None:
        # only the items holding such a link are read, each by its key
        bound = _Bound(f"{bound.items}{_linked_items(table)}", "loom.document_facet_items")
        explode = (
            f" INNER JOIN ({_table_links(table, scope)}) AS lk"
            " ON lk.namespace = it.k_ns AND lk.from_address = it.k_uri"
        )
    inner = _item_projection(
        spec,
        scope,
        derived.family,
        frozenset(item_cols),
        bound,
        extra=sorted(set(fields)),
        keyed=derived.explode_links is not None,
    )
    return f"(SELECT {', '.join(select) or '1 AS `one`'} FROM {inner} AS it{explode})"


def _linked_items(table: str) -> str:
    """The condition that keeps a link table's item reads, of documents and facets, to the
    items holding a link of its relation to one of its targets. It reads the links without
    FINAL: a superset, which the join to the live links narrows."""
    return (
        " AND (namespace, source_uri) IN (SELECT namespace, from_address FROM loom.item_links"
        " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
        f" AND relation = {{lg_{table}_rel:String}}"
        f" AND to_address IN {{lg_{table}_tk:Array(String)}})"
    )


def _table_links(table: str, scope: ReadScope) -> str:
    """A link table's links: the strong links of its relation to one of its targets
    (`_strong_links`), one row per link of an owner namespace, as a link read joins a
    link's rows, with the attributes of its first asserter. A target is a node no item is
    stored at, so the link's owner alone decides whether the caller reads it."""
    rows = _strong_links(
        scope,
        "namespace, from_address, to_address, asserter, attributes",
        f"relation = {{lg_{table}_rel:String}} AND to_address IN {{lg_{table}_tk:Array(String)}}",
    )
    return (
        "SELECT namespace, from_address, to_address, argMin(attributes, asserter) AS attributes"
        f" FROM ({rows}) GROUP BY namespace, from_address, to_address"
    )


def _strong_links(scope: ReadScope, columns: str, relation: str) -> str:
    """`columns` of each live strong link of the read namespaces whose relation the
    condition `relation` admits, asserted by a document the caller reads and by no
    extractor version the scope serves as a lead. No row stored under a derived rule's
    name is a link: a rule's links are computed at read."""
    owners = (
        "SELECT namespace, source_uri FROM loom.documents FINAL"
        f" WHERE org = {{lg_org:String}} AND {scope.label_sql}"
        " AND superseded_at IS NULL AND empty(access_keys)"
    )
    return (
        f"SELECT {columns} FROM loom.item_links FINAL"
        " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
        " AND authority = 'strong' AND removed = 0"
        f" AND {relation}"
        " AND relation NOT IN {lg_rule_names:Array(String)}"
        " AND NOT (startsWith(asserter, 'extractor:')"
        " AND (namespace, asserter) NOT IN {lg_strong_extractors:Array(Tuple(String, String))})"
        " AND (valid_to = toDateTime64(0, 3, 'UTC') OR valid_to > now64(3))"
        f" AND (namespace, owner_uri) IN ({owners})"
    )


def _edges_projection(spec: StoreSpec, scope: ReadScope) -> str:
    """Every strong link (`_strong_links`) between two items the caller reads, of a
    relation the spec maps to an edge type, in the contract's form, its ends followed
    through `moved` aliases. Only unbound list statements read it: a bound reader takes an
    item's links by its own keys."""
    moved = (
        "SELECT alias_address AS a, any(canonical_address) AS c FROM loom.address_aliases FINAL"
        " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
        " AND reason = 'moved' AND removed = 0 GROUP BY alias_address"
    )
    key = "if(d.host_document_id != '', d.host_document_id, d.source_uri)"
    ends = " UNION ALL ".join(
        f"SELECT d.source_uri AS address, {item_ids.item_id_sql(family, key)} AS id,"
        f" '{EDGE_TYPE[family]}' AS type"
        f" FROM ({_documents(family, scope, ['id'], _Bound())}) AS d"
        for family in sorted(spec.kinds or {})
    )
    links = _strong_links(
        scope,
        "relation, asserted_at, from_address, to_address",
        "relation IN {lg_rel_names:Array(String)}",
    )
    return (
        "(SELECT fe.id AS `from_id`, fe.type AS `from_type`, te.id AS `to_id`,"
        " te.type AS `to_type`,"
        " transform(l.relation, {lg_rel_names:Array(String)}, {lg_rel_types:Array(String)}, '')"
        " AS `rel_type`, toDateTime64(min(l.asserted_at), 3) AS `created_at`"
        " FROM (SELECT k.relation AS relation, k.asserted_at AS asserted_at,"
        " if(af.c != '', af.c, k.from_address) AS from_end,"
        " if(at.c != '', at.c, k.to_address) AS to_end"
        f" FROM ({links}) AS k"
        f" LEFT JOIN ({moved}) AS af ON af.a = k.from_address"
        f" LEFT JOIN ({moved}) AS at ON at.a = k.to_address) AS l"
        f" INNER JOIN ({ends}) AS fe ON fe.address = l.from_end"
        f" INNER JOIN ({ends}) AS te ON te.address = l.to_end"
        " GROUP BY from_id, from_type, to_id, to_type, rel_type)"
    )


# --- the item documents and the binding's health -------------------------------------


def located_sql(scope: ReadScope) -> str:
    """The live documents the caller reads at the addresses `lg_located` names: each one's
    namespace and address, a row per namespace that holds it."""
    return (
        "SELECT namespace, source_uri FROM loom.documents FINAL"
        f" WHERE org = {{lg_org:String}} AND {scope.label_sql}"
        " AND superseded_at IS NULL AND empty(access_keys)"
        " AND source_uri IN {lg_located:Array(String)}"
    )


def _family_documents(spec: StoreSpec, scope: ReadScope, *, with_ids: bool) -> str:
    """Every family's item documents the caller reads, each row naming its family, with its
    host document id when `with_ids`."""
    cols = "namespace, source_uri, host_document_id" if with_ids else "namespace, source_uri"
    wanted = ["id"] if with_ids else []
    return " UNION ALL ".join(
        f"SELECT '{family}' AS family, {cols} FROM ({_documents(family, scope, wanted, _Bound())})"
        for family in sorted(spec.kinds or {})
    )


def items_sql(spec: StoreSpec, scope: ReadScope) -> str:
    """How many items of each family the caller reads (`n`), and of those how many have an
    id that follows their address (`unkeyed`: a copy's document holds no host document
    id), in one read of the documents. An item is its address: one stored in two read
    namespaces, or in one and its shadow, counts once."""
    return (
        "SELECT family, uniqExact(source_uri) AS n,"
        " uniqExactIf(source_uri, host_document_id = '') AS unkeyed"
        f" FROM ({_family_documents(spec, scope, with_ids=True)}) GROUP BY family"
    )


def facet_counts_sql(spec: StoreSpec, scope: ReadScope) -> str:
    """How many items of each family the caller reads hold each facet field that
    `lg_fields` names, an item counted once by its address as `items_sql` counts it."""
    return (
        "SELECT d.family AS family, f.field AS field, uniqExact(d.source_uri) AS n"
        f" FROM ({_family_documents(spec, scope, with_ids=False)}) AS d"
        " INNER JOIN (SELECT DISTINCT namespace, source_uri, field"
        " FROM loom.document_facets FINAL"
        " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
        " AND field IN {lg_fields:Array(String)} AND removed = 0) AS f"
        " ON f.namespace = d.namespace AND f.source_uri = d.source_uri"
        " GROUP BY family, field"
    )


def edge_counts_sql(spec: StoreSpec, scope: ReadScope) -> str:
    """How many edges of each type the binding serves the caller: the edges projection's
    rows, strong links between two items it reads."""
    return f"SELECT rel_type, count() AS n FROM {_edges_projection(spec, scope)} GROUP BY rel_type"


# A statement's text by its shape, every value bound: it holds no row, so it never expires.
_PROJECTIONS: TtlCache[tuple[Any, ...], str] = TtlCache(
    math.inf, name="tracker.loom_store_projections", maxsize=512
)


def projections(
    spec: StoreSpec,
    scope: ReadScope,
    columns: Mapping[str, frozenset[str]],
    bound: ItemBound | None = None,
) -> dict[str, str]:
    """The projection of each table of `columns` the spec maps, reading those columns,
    under `scope`'s label condition and `bound`, cached by their shapes."""
    out: dict[str, str] = {}
    digest = spec_digest(spec)
    shape = bound.shape if bound is not None else ""
    for table, cols in columns.items():
        key = (digest, scope.shape, table, tuple(sorted(cols)), shape)
        text = _PROJECTIONS.get(key)
        if text is None:
            text = _projection(spec, scope, table, cols, bound)
            _PROJECTIONS.put(key, text)
        out[table] = text
    return out


def _projection(
    spec: StoreSpec,
    scope: ReadScope,
    table: str,
    cols: frozenset[str],
    bound: ItemBound | None,
) -> str:
    if table == "edges":
        return _edges_projection(spec, scope)
    rendered = _render_bound(spec, table, bound)
    if table in ITEM_TABLES:
        return _item_projection(spec, scope, _family_of(spec, table), cols, rendered)
    return _derived_projection(spec, scope, table, cols, rendered)


def _put(sql: str, table: str, text: str) -> str:
    """`sql` with each reference to the logical `table` replaced by `text` verbatim."""
    pattern = re.compile(_TABLE_RE.format(db=LOOM_STORE_DB, table=re.escape(table)))
    return pattern.sub(lambda _m: text, sql)


def rewrite(
    sql: str, spec: StoreSpec, scope: ReadScope, bound: ItemBound | None = None
) -> tuple[str, dict[str, Any]]:
    """`sql` with each logical table it names replaced by its projection, a table the spec
    does not project by an empty stub, and the bound's values to bind. Raises
    `MappingError` when a reference to the store is left: the read fails closed. A refs
    bound names at most `BOUND_REFS_MAX` refs."""
    rep = report(spec)
    named = {
        t
        for t in COLUMNS_READ
        if re.search(_TABLE_RE.format(db=LOOM_STORE_DB, table=re.escape(t)), sql)
    }
    mapped = {t for t in named if t in rep.mapped}
    extra: dict[str, Any] = {}
    if bound is not None and bound.refs:
        if len(bound.refs) > BOUND_REFS_MAX:
            raise ValueError(f"a refs bound names at most {BOUND_REFS_MAX} refs")
        kinds = spec.kinds or {}
        for family in sorted({_family_of(spec, t) for t in mapped if t != "edges"} & set(kinds)):
            template = kinds[family].address
            addresses = {a for ref in bound.refs if (a := address_of(template, ref)) is not None}
            extra[f"lg_{family}_bound"] = sorted(addresses)
    elif bound is not None and bound.facet is not None:
        column, values = bound.facet
        fields = {f for t in mapped if (f := _bound_field(spec, t, column)) is not None}
        if len(fields) == 1:
            extra["lg_bf"], extra["lg_bv"] = fields.pop(), sorted(set(values))
        else:
            bound = None
    p = projections(spec, scope, {t: referenced(sql, t) for t in mapped}, bound)
    for table in named:
        sql = _put(sql, table, p[table] if table in p else stub_sql(table))
    left = re.search(rf"(?<![\w.]){LOOM_STORE_DB}\.(\w+)", sql)
    if left is not None:
        raise MappingError(
            f"the statement reads {left.group(1)}, which a binding on Loom's store does not project"
        )
    return sql, extra


def reset_for_tests() -> None:
    _PROJECTIONS.clear()
    parse_spec.cache_clear()
    _report.cache_clear()


__all__ = [
    "BOUND_REFS_MAX",
    "CORE_COLUMNS",
    "DERIVABLE",
    "EDGE_TYPE",
    "GITHUB_COLUMNS",
    "GITHUB_FAMILIES",
    "ITEM_TABLE",
    "LINK_TABLES_MIGRATION",
    "LOOM_STORE_DB",
    "NEEDS_READ_NAMESPACES",
    "TARGETS_MAX",
    "TARGET_VALUE_CHARS",
    "TRACKER_STORE_MIGRATION",
    "DerivedTable",
    "FamilySpec",
    "ItemBound",
    "StoreSpec",
    "address_of",
    "address_prefixes",
    "address_regex",
    "default_spec",
    "edge_counts_sql",
    "facet_counts_sql",
    "filled",
    "items_sql",
    "link_attributes",
    "located_sql",
    "lower_cases",
    "parse_spec",
    "projections",
    "read_params",
    "reads_links",
    "ref_of_address",
    "referenced",
    "report",
    "report_for",
    "rewrite",
    "spec_digest",
    "spelled",
]

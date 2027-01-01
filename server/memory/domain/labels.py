"""Who writes, for the labels a write carries (docs/architecture/labels.md).

A request is written by a bot or by a person (`writer_of`), and belongs to one run family:
the subject whose runs its reads may join (`principal_of`). A bot that holds a person's
delegation, or a trusted caller acting for a person, reads in the bot's family; a person's
own token and a public client read in the person's. A personal agent writes by the
person's rule but reads in a family of its own, its subject: the person's runs take none
of its reads. The rule reads the token's verified claims only (`Claims`): the app layer
copies them out of the request's authorization, with the person behind the credential, so
this module stays pure.

A run's reads are recorded under its run key (`run_key`), and a bot's also under the key
of the token it read with (`token_run_key`): a write of the bot outside any run is
labelled from what that token read for the same delegator and audience.

A write's label is computed from what the app layer gathered (`Evidence`) and what holds
for its target (`TargetFacts`) by `compute`: the entries a reader of the row must hold,
the namespaces the removal rules dropped, or the refusal when no label can be computed.

A key has one current version across a target and its shadow: `pair_of` splits a key's
live versions under both names into the one a request is served and the rest, and a
revision stores the `union` of the label it replaces and its own, held to the width limit
where it widens the label (`widened`). A person's kept version of a key stands beside that
shared version: the person is served the newer of the two, every other reader the shared
one, and no write beside it removes it.

A worker derives only from rows `derivable` keeps, and a derived row with text of its own
carries their removals (`removals_of`).

A read that serves a mirrored document is recorded as item entries (`ItemEntry`) under each
run that holds it and under the reader's writer identity; `item_evidence` keeps those that
attribute a write. A mirror's namespace entry never joins a label of a write that stores
content: the items carry what it read, and `decide` settles how such a write is stored
(`Rule`, `Resolved`): for the target's readers that every item's list admits, in its
person's own scope, for its writer alone, or refused.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, cast

from server.core import label_scope, naming
from server.core.errors import LabelledCopyRefusedError
from server.core.label_scope import (
    PERSON_ENTRY_PREFIX,
    ItemRef,
    LabelScope,
    RemovalRule,
    entry_namespace,
    person_parts,
)
from server.core.label_scope import is_person_entry as is_person_entry
from server.core.label_scope import person_of as person_of
from server.core.per_item_scope import Rows
from server.core.principals import BOT_CREDENTIALS, PERSON_CREDENTIALS, bot_of

WriterRule = Literal["bot", "person"]
WriterKind = Literal[
    "registered_bot",
    "agent",
    "service_account",
    "minted",
    "workload",
    "person",
    "personal_agent",
    "public_client",
]
# The rule each credential kind a token names (`ck`) follows.
RULE_OF: Final[Mapping[str, WriterRule]] = MappingProxyType(
    {**dict.fromkeys(BOT_CREDENTIALS, "bot"), **dict.fromkeys(PERSON_CREDENTIALS, "person")}
)
# The writer rule and kind of a label no write computed (`stored_label` of a
# server-internal write): it names no writer.
NOT_COMPUTED: Final = ""


@dataclass(frozen=True, slots=True)
class Claims:
    """What the writer rule reads of a request's token. `person` is the person behind the
    credential (a sign-in, a personal token, a root user token; '' for any other);
    `bot_flagged` whether the token carries a registered bot's flags; `credential_kind`
    the kind the token names (its `ck` claim; '' for a token minted without one)."""

    subject: str
    token_id: str = ""
    act: str = ""
    impersonated_by: str = ""
    is_service_account: bool = False
    creator: str = ""
    reads_as_creator: bool = False
    bot_flagged: bool = False
    person: str = ""
    credential_kind: str = ""


@dataclass(frozen=True, slots=True)
class Principal:
    """The writer of a request: its token's subject, the bot a delegation reads for
    (`act`), the trusted caller acting for the subject (`impersonated_by`), the writer rule
    and kind, the run family, the token's id, and the subject a bot reads for ('' on its
    own token)."""

    subject: str
    act: str
    impersonated_by: str
    rule: WriterRule
    kind: WriterKind
    family: str
    token_id: str
    delegator: str

    @property
    def principal_set(self) -> str:
        """The three principals of the request, as a row stores them."""
        return f"{self.subject}|{self.act}|{self.impersonated_by}"

    @property
    def bot_name(self) -> str:
        """The registered name of the bot whose family this is (`x` for `sa:x` and its
        agents `sa:x:<agent>`); '' for a family that is no bot."""
        return bot_of(self.family)


def writer_of(claims: Claims | None) -> tuple[WriterRule, WriterKind]:
    """The writer rule and kind of a request: the kind its token names, else the kind its
    other claims show, first match wins. With auth off every request is the one person's."""
    if claims is None:
        return "person", "person"
    kind = claims.credential_kind
    if claims.impersonated_by:
        # A trusted caller acting for a person follows the bot rules, whatever its token is.
        bot_kind = kind if RULE_OF.get(kind) == "bot" else "registered_bot"
        return "bot", cast("WriterKind", bot_kind)
    if kind in RULE_OF:
        # A delegation token of a public client names `public_client`: it acts for the
        # person it signed in, and follows the person rules.
        return RULE_OF[kind], cast("WriterKind", kind)
    if claims.act:
        # A delegation token minted without a kind: the bot reads as the person.
        return "bot", "registered_bot"
    if claims.is_service_account and claims.creator and claims.reads_as_creator:
        return "person", "personal_agent"
    if claims.is_service_account:
        return "bot", "registered_bot" if claims.bot_flagged else "service_account"
    if claims.person:
        return "person", "person"
    return "bot", "minted"


def principal_of(claims: Claims | None) -> Principal | None:
    """The writer of a request; None with auth off, where no run has a family."""
    if claims is None:
        return None
    rule, kind = writer_of(claims)
    if claims.act and rule == "bot":
        family = claims.act
    elif claims.impersonated_by:
        family = claims.impersonated_by
    else:
        family = claims.subject
    acted_for = bool(claims.act or claims.impersonated_by)
    return Principal(
        subject=claims.subject,
        act=claims.act,
        impersonated_by=claims.impersonated_by,
        rule=rule,
        kind=kind,
        family=family,
        token_id=claims.token_id,
        delegator=claims.subject if acted_for else "",
    )


def run_key(run_id: str) -> str:
    """The run key a run's reads are recorded under."""
    return f"run:{run_id}"


def token_run_key(p: Principal, audience: str) -> str:
    """The run key a bot's reads are recorded under for its token, per delegator and
    audience ('' for none)."""
    return f"tok:{p.token_id}:{p.delegator}:{audience}"


# --- Computing a write's label ------------------------------------------------------------

Declaration = Literal["", "external", "implicit", "complete"]
# `items_unrecorded`: a write whose mirrors only item entries can carry, while not every
# live replica records them (`compute`); the app answers it as the fleet gate does.
RefusalReason = Literal[
    "derived_from_mirror",
    "label_too_wide",
    "derivation_required",
    "derivation_pending",
    "items_unrecorded",
]


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a write's label is computed from, each as label entries ('<ns>#<inc>', or a
    person entry whole): the request run and its parent chain (`run`, only when the run is
    in the writer's family, `run_present`; a person's only where the target labels people's
    writes), whether a run of it or the cited run lost reads (`run_incomplete`), and the
    audiences its reads were made for (`run_audiences`, with those of a cited run of the
    writer's own family); a bot's token run for the write's delegator and audience
    (`token_run`); a cited run (`cited_run`, accepted when `cited`), and the audiences of one
    a companion writer cites (`cited_audiences`); the entries the readable `derived_from`
    items contribute; the declared `labels` (`declared`, sent when `labels_given`, `[]`
    included), of which `unread` are those of namespaces the writer does not read; whether
    that `[]` is an ingest op's own, given only when no run of the write recorded a read
    (`implicit`); the audience the write is made for (`request_audience`); and
    `derived_from_complete` (`complete`)."""

    run: tuple[str, ...] = ()
    run_recorded: bool = False
    run_present: bool = False
    run_incomplete: bool = False
    run_audiences: tuple[str, ...] = ()
    token_run: tuple[str, ...] = ()
    token_recorded: bool = False
    cited_run: tuple[str, ...] = ()
    cited: bool = False
    cited_audiences: tuple[str, ...] = ()
    derived_from: tuple[str, ...] = ()
    derived_from_given: bool = False
    declared: tuple[str, ...] = ()
    labels_given: bool = False
    unread: tuple[str, ...] = ()
    implicit: bool = False
    request_audience: str = ""
    complete: bool = False


@dataclass(frozen=True, slots=True)
class TargetFacts:
    """What holds now for the target of a write: its default label, whether the public
    reaches it, the input namespaces granted to the public, those granted to everyone in
    the org with the removal rule each takes (`everyone` or `org_readable`), the input
    namespaces that are access mirrors, the person writer's own personal collection ('' for
    any other writer), and whether the target labels people's writes from their runs
    (`label_person_writes`)."""

    namespace: str
    default_label: frozenset[str] = frozenset()
    public_reachable: bool = False
    granted_public: frozenset[str] = frozenset()
    granted_everyone: Mapping[str, RemovalRule] = field(
        default_factory=lambda: MappingProxyType({})
    )
    mirrors: frozenset[str] = frozenset()
    personal_collection: str = ""
    label_person_writes: bool = False


@dataclass(frozen=True, slots=True)
class ItemEntry:
    """One per-item read a run record holds: the item, the person it was read as ('' for a
    bot read under an audience), the person a delegated or acting-for read was made for
    ('' for none), the audience it was read for, its newest read and the run key it is
    recorded under."""

    item: ItemRef
    reader_person: str
    delegator: str
    audience: str
    read_at: datetime
    key: str


@dataclass(frozen=True, slots=True)
class MirrorRead:
    """A read row of an access mirror a run record holds: the key that holds it, the
    mirror, and its first read."""

    key: str
    mirror: str
    first_at: datetime


@dataclass(frozen=True, slots=True)
class ItemEvidence:
    """The per-item reads that attribute a write (`entries`), and what holds it because
    reads it may draw on were not all recorded. A run's hold, the cited run's included,
    lasts as long as the run's record: a run key lost item reads (`incomplete`), or the run
    read a mirror its record may hold no item of (`mirror_without_items`). The writer
    identity's lapses as its reads leave `labels_token_run_window_s`: its key lost item
    reads (`identity_incomplete`), or a bot's token run read a mirror by `unrecorded_until`,
    the latest a read may have recorded no items, while that time is within the window
    (`token_unrecorded`). Then whether a level held more item entries than were read
    (`truncated`), the items of what the write's `derived_from` cites, read by the writer
    as it writes (`cited`): a mirrored copy, and the items a cited row's label carries, and
    whether every live replica records item entries (`recorded`): only then do they stand
    in for the mirrors the write's runs read (`compute`'s `items_recorded`), and only then
    is a mirror named."""

    entries: tuple[ItemEntry, ...] = ()
    incomplete: bool = False
    mirror_without_items: tuple[str, ...] = ()
    identity_incomplete: bool = False
    token_unrecorded: tuple[str, ...] = ()
    unrecorded_until: datetime = datetime.min
    truncated: bool = False
    cited: tuple[ItemRef, ...] = ()
    recorded: bool = False


def item_evidence(
    items: Iterable[ItemEntry],
    mirror_reads: Iterable[MirrorRead],
    *,
    lost: Collection[str],
    writer_key: str,
    context: tuple[str, str] | None,
    recorded: bool,
    token_reads: Iterable[MirrorRead],
    unrecorded_until: datetime,
    since: datetime,
    truncated: bool = False,
) -> ItemEvidence:
    """The item evidence of a write's item entries, of `lost`, the keys that lost item
    reads, of `mirror_reads`, each read row of a mirror its runs' and its cited run's
    records hold, and of `token_reads`, those of a bot's token run. An entry under
    `writer_key` attributes only when its (delegator, audience) is `context`, the write's
    own, for a writer that keeps contexts apart (None for any other); an entry under a run
    attributes whatever its context. A run's mirror read has its items only when a kept
    entry of that mirror is recorded under its key, which holds the items of each read of
    it, and it was first made after `unrecorded_until`: an entry recorded since says
    nothing of a read made by then, whose items may have gone unrecorded. A token run's
    items go under `writer_key`, whose entries count only from `since`, the start of
    `labels_token_run_window_s`: its read first made by `unrecorded_until` may stand for a
    read within the window that recorded no items while that time is within it, and one
    made after recorded every item of it the window holds. `recorded`: whether every live
    replica records item entries; until then no read has one, and the mirrors read are
    left to the label rules (`compute`). `truncated`: whether a level of those reads held
    more item entries than it returned."""
    kept = tuple(
        e
        for e in items
        if context is None or e.key != writer_key or (e.delegator, e.audience) == context
    )
    incomplete = any(key != writer_key for key in lost)
    identity_incomplete = writer_key in lost
    if not recorded:
        return ItemEvidence(
            kept, incomplete, identity_incomplete=identity_incomplete, truncated=truncated
        )
    held = {(e.key, e.item.mirror) for e in kept}
    bare = {
        r.mirror
        for r in mirror_reads
        if r.first_at <= unrecorded_until or (r.key, r.mirror) not in held
    }
    unrecorded: set[str] = set()
    if unrecorded_until >= since:
        unrecorded = {r.mirror for r in token_reads if r.first_at <= unrecorded_until}
    return ItemEvidence(
        kept,
        incomplete,
        tuple(sorted(bare)),
        identity_incomplete=identity_incomplete,
        token_unrecorded=tuple(sorted(unrecorded)),
        unrecorded_until=unrecorded_until,
        truncated=truncated,
        recorded=True,
    )


# --- The outcome of a write drawn from per-item reads ---------------------------------------

# What a write asks for content drawn from per-item reads (`per_item_outcome`): settled by
# the rules (`auto`), stored for the target's readers that every item's list admits
# (`labelled`), or kept in the writing person's own scope (`kept`).
Outcome = Literal["auto", "labelled", "kept"]
# What such a write became: no item attributed it (`none`), `labelled`, `kept`, `withheld`
# (a writer with no person past the width: stored for that writer alone), or `refused`.
Settled = Literal["none", "labelled", "kept", "withheld", "refused"]
# Why a write was not stored for every reader of its target.
WithheldReason = Literal["derived_from_mirror", "per_item_label_too_wide"]
# A way forward such an answer offers: an admin's change of a setting, or a dashboard link
# (publish the kept row, or ask the people who could publish it).
Route = Literal[
    "isolates_contexts", "label_person_writes", "publish_in_dashboard", "request_publication"
]


@dataclass(frozen=True, slots=True)
class Rule:
    """What settles a write's outcome beside its items and its person: what it asks for,
    whether its target labels people's writes, whether it revises its own person's kept
    row, and the widths past which a label carries items no more (`max_items`) and a write
    is refused (`kept_max`)."""

    requested: Outcome
    label_person_writes: bool
    revising_kept: bool
    max_items: int
    kept_max: int


@dataclass(frozen=True, slots=True)
class Resolved:
    """How a write drawn from per-item reads was settled: the outcome, the items its label
    carries, its person ('' for none), why it may not be stored for every reader
    (`reason`; None for a write no item attributes and for a refusal), why the outcome it
    asked for was not served (`applied`: '' or `no_person`), whether the readers' check
    settled it (`by_readers`), how many readers of the target the items' lists leave out
    (`outside`, None when not counted), where a kept or withheld row is stored (`kept_in`:
    its target and user), the ways forward its answer offers (`routes`), whether the
    answer may name the items (`names_items`: every item's list admits the caller), and
    the (memory id, key) of the shared version a kept row left as it was
    (`shared_unchanged`; None for none)."""

    outcome: Settled
    items: tuple[ItemRef, ...] = ()
    person: str = ""
    reason: WithheldReason | None = None
    applied: str = ""
    by_readers: bool = False
    outside: int | None = None
    kept_in: tuple[str, str] | None = None
    routes: tuple[Route, ...] = ()
    names_items: bool = False
    shared_unchanged: tuple[str, str] | None = None


NOT_ATTRIBUTED: Final = Resolved("none")


@dataclass(frozen=True, slots=True)
class RevisedRow:
    """The row a write revises or copies: the items its label carries, whether its label
    holds a kept entry and that entry's person, and its target (`home`)."""

    items: tuple[ItemRef, ...]
    kept: bool
    person: str
    home: str


def _settled(items: Sequence[ItemRef], person: str, rule: Rule) -> Resolved | None:
    """The outcome every row above the readers' row of `decide` gives, first that holds;
    None when none does."""
    n = len(items)
    if n > rule.kept_max:
        return Resolved("refused", tuple(items), person)
    if rule.requested == "kept" and person:
        return Resolved("kept", tuple(items), person, "derived_from_mirror")
    if n > rule.max_items:
        outcome: Settled = "kept" if person else "withheld"
        return Resolved(outcome, tuple(items), person, "per_item_label_too_wide")
    if not person:
        applied = "no_person" if rule.requested == "kept" else ""
        return Resolved("labelled", tuple(items), "", "derived_from_mirror", applied)
    if rule.revising_kept and rule.requested != "labelled":
        return Resolved("kept", tuple(items), person, "derived_from_mirror")
    if rule.requested == "labelled" or (rule.label_person_writes and rule.requested == "auto"):
        return Resolved("labelled", tuple(items), person, "derived_from_mirror")
    return None


def needs_readers(items: Sequence[ItemRef], person: str, rule: Rule) -> bool:
    """Whether `decide` reaches its readers' row for `items`: only then are the target's
    readers read and checked against every item's list."""
    return _settled(items, person, rule) is None


def decide(
    items: Sequence[ItemRef], person: str, rule: Rule, *, readers_admitted: bool | None
) -> Resolved:
    """The outcome of a write whose label carries `items`, first row that holds: refused
    past `kept_max`; kept when its person asks for it; past `max_items` kept, or withheld
    for a writer with no person; labelled for a writer with no person (a `kept` request
    is served `labelled`, `applied` saying why); kept for a revision of its person's own
    kept row unless `labelled` is asked; labelled when asked, or when the target labels
    people's writes and nothing is asked; labelled when every reader of the target is
    admitted by every item's list (`readers_admitted`, read only here); else kept. A
    write with no item is not attributed."""
    if not items:
        return NOT_ATTRIBUTED
    settled = _settled(items, person, rule)
    if settled is not None:
        return settled
    if readers_admitted:
        return Resolved("labelled", tuple(items), person, "derived_from_mirror", by_readers=True)
    return Resolved("kept", tuple(items), person, "derived_from_mirror", by_readers=True)


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a write's label cannot be computed or stored: the wire reason, the namespaces
    the writer read or declared that it names, for `label_too_wide` its cause (`width`, or
    `persons` for a label of more than one person), and the setting that makes the refusal
    apply (`label_person_writes`; '' for none)."""

    reason: RefusalReason
    namespaces: tuple[str, ...] = ()
    cause: str = ""
    setting: str = ""


@dataclass(frozen=True, slots=True)
class LabelSet:
    """A write's label: the entries a reader must hold, the removal entries
    ('<ns>#<inc>:<rule>') of what the removal rules dropped, the writer rule and kind
    (`NOT_COMPUTED` for a label no write computed), the declaration it rests on
    (`external` for content from outside Loom, `implicit` for an ingest write whose runs
    recorded no read, `complete` for one built from its declarations alone), whether a
    write computed it (`checked`; false for a stored label that a server-internal write
    keeps), and the run and items it cites (`memory:<ns>/<key>`, `knowledge:<ns>/<uri>`).
    The write's audit row keeps those, except a document reference when the label carries
    `items` (`labels.audited_refs`), with the namespaces only the bot's token run read,
    left out because its run recorded reads (`token_run_excluded`), those its runs read
    that a declared-complete label leaves out (`excluded_reads`), and the bot a public
    client's delegation reads for (`act`). A label of a write drawn from per-item reads also carries
    their items, the id of their interned set (`item_set_id`, 0 for none) and how the write
    was settled (`resolved`, None when the write itself read no item)."""

    entries: tuple[str, ...]
    reach_removed: tuple[str, ...]
    writer_rule: WriterRule | Literal[""]
    writer_kind: WriterKind | Literal[""]
    declaration: Declaration = ""
    checked: bool = True
    derived_from_run: str = ""
    derived_from: tuple[str, ...] = ()
    token_run_excluded: tuple[str, ...] = ()
    excluded_reads: tuple[str, ...] = ()
    act: str = ""
    items: tuple[ItemRef, ...] = ()
    item_set_id: int = 0
    resolved: Resolved | None = None

    @property
    def label_set_id(self) -> int:
        """The id of the label (`label_scope.label_identity`): of its entries, with its
        item set's id beside them when it carries items; 0 when it holds neither."""
        return label_scope.label_identity(self.entries, self.item_set_id)

    @property
    def attributed(self) -> bool:
        """Whether this write's own per-item reads settled the label (`resolved`): its item
        set is stored first when the label is (`labels.record_write`). A label read from a
        stored row names a set stored already."""
        return self.resolved is not None

    @property
    def stored_apart(self) -> bool:
        """Whether a row of this label is stored in its target's derived shadow: it names
        an entry or carries items."""
        return bool(self.entries or self.item_set_id)

    @property
    def names(self) -> tuple[str, ...]:
        """The namespaces of the entries, sorted, as a refusal or an answer names them
        (`input_namespaces`)."""
        return tuple(sorted({entry_namespace(e) for e in self.entries}))

    @property
    def person(self) -> str:
        """The person of the label's person entry, whose row it is ('' for none). A writer
        identity's kept entry names no person."""
        return next(
            (
                person_of(e)
                for e in self.entries
                if is_person_entry(e) and not label_scope.is_writer_entry(e)
            ),
            "",
        )

    def to_json(self) -> dict[str, Any]:
        """The label as a JSON object, for a write that stores it later (`from_json`)."""
        return dataclasses.asdict(self)

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> LabelSet:
        """The label `to_json` gave, its lists read back as tuples; a key of a later build
        is left out."""
        known = {f.name for f in dataclasses.fields(cls)}
        fields: dict[str, Any] = {
            k: tuple(v) if isinstance(v, list) else v for k, v in raw.items() if k in known
        }
        return cls(**fields)


def person_entry(audience: str, family: str) -> str:
    """The entry a read for the single-person audience `user:<P>` gives a write of the bot
    family `family`: `user:<p>/<family>`, the person lower-cased."""
    return f"{audience.lower()}/{family}"


def _plain(entry: str) -> str:
    """The plain person entry `user:<p>` of a person entry or a single-person audience, the
    person lower-cased: served to the person alone."""
    return f"{PERSON_ENTRY_PREFIX}{person_of(entry)}"


def _normal(entry: str, family: str) -> str:
    """A person entry as a write of `family` carries it: `user:<p>/<family>` kept, any
    other bot's form read as the plain `user:<p>`."""
    _, bot = person_parts(entry)
    plain = _plain(entry)
    return f"{plain}/{bot}" if bot == family else plain


def compute(
    ev: Evidence,
    t: TargetFacts,
    rule: WriterRule,
    kind: WriterKind,
    *,
    max_namespaces: int,
    family: str,
    item_mirrors: frozenset[str] | None = None,
    items_recorded: bool = False,
) -> LabelSet | Refusal:
    """A write's label, or the first refusal that applies: a person's write from a run
    that lost reads, that continues one or that cites one, or a personal agent's that
    declares nothing, into a target that labels people's writes; a mirror in what it read
    or declared; a label that names more than `max_namespaces` namespaces after the
    removals, or more than one person; a bot's write that declares no derivation (or
    declares content from outside Loom after reading some). A write that carries per-item
    entries (`item_mirrors`, the mirrors of the items its `derived_from` cites; None for an
    op that carries none) leaves out the access mirrors its runs read, whose items its item
    entries carry (`decide`), and refuses only a mirror its `labels` declare or its
    `derived_from` names with no item of it; until every live replica records item entries
    (`items_recorded`) no read has one, so a write that gathers mirrors, none of them
    refused so, is refused `items_unrecorded`. `family` is the writer's run family, which
    a person entry of a bot's write names."""
    if ev.complete:
        # Declared complete (the app admitted only a bot registered to declare): its
        # declarations alone; what its runs read is audited, never added.
        if not (ev.derived_from_given or ev.labels_given):
            return Refusal("derivation_required")
        gathered = {*ev.derived_from, *ev.declared}
    elif rule == "bot":
        # A bot's token run counts only when its run and chain recorded nothing.
        base = ev.run if ev.run_recorded else ev.token_run
        gathered = {*base, *ev.derived_from, *ev.cited_run, *ev.declared}
    else:
        # A person's run is read only where the target labels people's writes; elsewhere
        # the person's own reach stands in for it.
        if t.label_person_writes and ev.run_incomplete:
            return Refusal("derivation_pending")
        declared = ev.derived_from_given or ev.labels_given
        if (
            t.label_person_writes
            and kind == "personal_agent"
            and not (ev.run_present or ev.cited or declared)
        ):
            return Refusal("derivation_required", setting="label_person_writes")
        base = ev.run if t.label_person_writes else ()
        gathered = {*base, *ev.derived_from, *ev.cited_run, *ev.declared}
    persons = _persons(ev, gathered, rule, family)
    gathered = {e for e in gathered if not is_person_entry(e)}
    if len({person_of(e) for e in persons}) > 1:
        return Refusal("label_too_wide", tuple(sorted(persons)), cause="persons")
    # A mirror's items each have their own readers: a write's item entries carry those its
    # runs read, while a whole mirror its `labels` declare, or one its `derived_from` names
    # with no item, cannot be carried.
    mirrors = {entry_namespace(e) for e in gathered if entry_namespace(e) in t.mirrors}
    if item_mirrors is not None:
        cited = {entry_namespace(e) for e in ev.derived_from} - item_mirrors
        whole = mirrors & ({entry_namespace(e) for e in ev.declared} | cited)
        if mirrors and not whole and not items_recorded:
            return Refusal("items_unrecorded", tuple(sorted(mirrors)))
        mirrors = whole
    if mirrors:
        return Refusal("derived_from_mirror", tuple(sorted(mirrors)))
    gathered = {e for e in gathered if entry_namespace(e) not in t.mirrors}
    entries, removed = _removals(gathered, t, rule, frozenset(ev.unread))
    # A person entry is never removed, and counts as one namespace.
    if (wide := widened([*entries, *persons], (), max_namespaces)) is not None:
        return wide
    declaration: Declaration = ""
    if ev.complete:
        declaration = "complete"
    elif rule == "bot":
        if ev.labels_given and not ev.declared:
            # `labels: []` declares content from outside Loom: what the run read refuses it.
            outside = sorted({entry_namespace(e) for e in (*ev.run, *ev.token_run)} - {t.namespace})
            if outside:
                return Refusal("derivation_required", tuple(outside))
            # A person entry rests on what was read for that person, as below.
            if not persons:
                declaration = "external"
        elif not ev.run_recorded and not ev.token_recorded:
            if not (ev.labels_given or ev.derived_from_given or ev.cited):
                return Refusal("derivation_required")
            if not entries and not persons:
                declaration = "external"
    if ev.implicit and not ev.complete and not ev.declared:
        # An ingest write's own `labels: []`, given only when no run of it recorded a read.
        declaration = "implicit"
    kept = {entry_namespace(e) for e in entries}
    return LabelSet(
        tuple(sorted({*entries, *persons})),
        tuple(sorted(removed)),
        rule,
        kind,
        declaration=declaration,
        token_run_excluded=_token_run_excluded(ev, t, rule, kept),
        excluded_reads=_excluded_reads(ev, t, rule, kept),
    )


def _persons(ev: Evidence, gathered: set[str], rule: WriterRule, family: str) -> set[str]:
    """The person entries of a bot's write: one per single-person audience its reads or
    the write were made for, naming the bot's family (none for a declared-complete write),
    the plain form for a run a companion writer cites, and those the gathered entries
    carry. A person's write carries none: the person may share what is theirs, and a
    person entry a person declares is refused before the rules run."""
    if rule != "bot":
        return set()
    persons: set[str] = set()
    if not ev.complete:
        audiences = {ev.request_audience, *ev.run_audiences}
        persons |= {person_entry(a, family) for a in audiences if is_person_entry(a)}
        persons |= {_plain(a) for a in ev.cited_audiences if is_person_entry(a)}
    persons |= {_normal(e, family) for e in gathered if is_person_entry(e)}
    return persons


def _token_run_excluded(
    ev: Evidence, t: TargetFacts, rule: WriterRule, kept: set[str]
) -> tuple[str, ...]:
    """The namespaces a bot's token run read that its label leaves out because its run
    recorded reads, but for those every reader of the target reaches anyway: audited,
    never added."""
    if rule != "bot" or not ev.run_recorded or ev.complete:
        return ()
    return _dropped(ev.token_run, t, rule, kept)


def _excluded_reads(
    ev: Evidence, t: TargetFacts, rule: WriterRule, kept: set[str]
) -> tuple[str, ...]:
    """What a declared-complete write's runs read that its label leaves out, but for what
    every reader of the target reaches anyway: audited, never added."""
    if not ev.complete:
        return ()
    return _dropped((*ev.run, *ev.token_run, *ev.cited_run), t, rule, kept)


def _dropped(
    read: Iterable[str], t: TargetFacts, rule: WriterRule, kept: set[str]
) -> tuple[str, ...]:
    """The namespaces of the read entries `read` that the label leaves out (not in `kept`),
    sorted, but for those every reader of the target reaches anyway."""
    names = {entry_namespace(e) for e in read if not is_person_entry(e)}
    return tuple(sorted(n for n in names - kept if _removal(n, t, rule) is None))


def _removal(namespace: str, t: TargetFacts, rule: WriterRule) -> str | None:
    """Why every reader of the target reaches `namespace` anyway: '' for the target itself
    and a person's own personal collection, which leave no entry; the removal rule
    otherwise; None when a reader must hold it."""
    if namespace == t.namespace or (rule == "person" and namespace == t.personal_collection):
        return ""
    if namespace in t.default_label:
        return "default_label"
    if namespace in t.granted_public:
        return "public"
    if not t.public_reachable and namespace in t.granted_everyone:
        return t.granted_everyone[namespace]
    return None


def _removals(
    gathered: set[str], t: TargetFacts, rule: WriterRule, unread: frozenset[str]
) -> tuple[list[str], list[str]]:
    """The entries a reader must hold, and the removal entries of those every reader of the
    target reaches anyway: the target itself, a person's own personal collection, the
    target's default label, what the public reaches, and what everyone in the org reaches
    when the public does not reach the target. An `unread` entry stays whatever these
    rules would say of it, so neither the label nor a refusal says what the grants of a
    namespace the writer does not read hold."""
    entries: list[str] = []
    removed: list[str] = []
    for e in sorted(gathered):
        why = _removal(entry_namespace(e), t, rule)
        if why == "":
            continue  # the target itself, or a person's own personal collection
        if why is None or e in unread:
            entries.append(e)
        else:
            removed.append(f"{e}:{why}")
    return entries, removed


def widened(
    entries: Sequence[str], over: Iterable[RowLabel], max_namespaces: int
) -> Refusal | None:
    """The `label_too_wide` refusal of a label of `entries` built over the stored labels
    `over` (none for a computed label, the replaced version's for a union, the merged
    rows' for a summary) when it names more than `max_namespaces` namespaces and more
    than each of them: the limit binds where a write widens a label, so a write that adds
    no namespace to a row stored under a higher limit keeps that row's label."""
    widest = max((len(_names(held)) for held, _removed in over), default=0)
    names = _names(entries)
    if len(names) <= max(max_namespaces, widest):
        return None
    return Refusal("label_too_wide", tuple(names), cause="width")


def _names(entries: Iterable[str]) -> list[str]:
    """The namespaces `entries` name, sorted, each once (a person entry whole)."""
    return sorted({entry_namespace(e) for e in entries})


# --- One current version per key --------------------------------------------------------

# A stored row's label: its entries (`input_namespaces`) and its removals (`reach_removed`).
RowLabel = tuple[tuple[str, ...], tuple[str, ...]]
# The label of a target row that names and drops no namespace.
UNLABELLED: Final[RowLabel] = ((), ())
# The source_trace of the tombstone a keyed write or a copy leaves on its key's version
# under the other name (`server.memory.app.labels.supersede_other_name`): the key lives on,
# with its memory id, in the row under the name the write stored.
SUPERSEDED_TRACE: Final = "superseded:label"


def column(row: Any, name: str, default: Any = None) -> Any:
    """A stored row's column: a mapping's key, or an object's attribute."""
    return row.get(name, default) if isinstance(row, Mapping) else getattr(row, name, default)


def left_by_a_move(row: Any) -> bool:
    """Whether a stored row is the version a write deleted under the other name of its key
    when it stored the key under this one (`SUPERSEDED_TRACE`): the memory lives on, with
    its id, in the row under the other name."""
    return (
        column(row, "tombstoned_at") is not None
        and column(row, "source_trace", "") == SUPERSEDED_TRACE
    )


def row_label(row: Any) -> RowLabel:
    """The label a stored row carries (a mapping or an object with the columns as
    attributes): `((), ())` for a row of a target that dropped no namespace."""
    return (
        tuple(sorted({str(e) for e in column(row, "input_namespaces") or ()})),
        tuple(sorted({str(e) for e in column(row, "reach_removed") or ()})),
    )


def kept_person(entries: Iterable[str]) -> str:
    """The person of a label's kept entry, lower-cased: '' for a label with none and for a
    writer identity's, which names no person."""
    kept = next((e for e in entries if label_scope.is_kept_entry(e)), "")
    return "" if not kept or label_scope.is_writer_entry(kept) else label_scope.person_of(kept)


def joined(*labels: RowLabel) -> RowLabel:
    """The label of a row built from every row of `labels`: each entry and each removal
    any of them carries, sorted."""
    entries = {e for label, _ in labels for e in label}
    removed = {r for _, rs in labels for r in rs}
    return tuple(sorted(entries)), tuple(sorted(removed))


@dataclass(frozen=True, slots=True)
class Pair[R]:
    """A key's live versions under a target and its shadow, as one request sees them.
    `served` is the newest version the request's label scope admits, under either name
    (after a rollback both names may hold a live version), or None; `hidden` the versions
    it does not admit; `live` every live version. A write compares against `served`
    alone, and a hidden version is never compared, inherited, counted or named.

    The key's kept side is its versions whose label holds a kept entry (`on_kept_side`):
    a person's own version of a shared key. `kept` is the newest of them the request is
    served, and `shared` the newest other one, so a person is served whichever is newer
    while every other reader reads the shared one. `kept_side` holds every live kept-side
    version, served or not: no write and no delete removes one in passing."""

    served: R | None
    hidden: tuple[R, ...]
    live: tuple[R, ...]
    kept: R | None = None
    shared: R | None = None
    kept_side: tuple[R, ...] = ()

    @property
    def serves_kept(self) -> bool:
        """Whether the version the request is served is a kept one."""
        return self.served is not None and self.served is self.kept

    def others(self, namespace: str, *, kept: bool = False) -> tuple[R, ...]:
        """Every live version under another name than `namespace`, the name a keyed write
        stored its row under or a delete removed its served version from: what goes with
        that row (a version under the same name is the one the row replaces). None for a
        `kept` write or delete, which leaves the shared version as it was, and never a
        kept-side version, which stays its person's whatever is written beside it."""
        if kept:
            return ()
        return tuple(
            r
            for r in self.live
            if column(r, "namespace") != namespace and not _among(r, self.kept_side)
        )

    def kept_version(self, row: R) -> bool:
        """Whether `row`, one of the pair's own, is on the kept side."""
        return _among(row, self.kept_side)

    def unserved(self) -> tuple[R, ...]:
        """The hidden versions a delete served none removes: never a kept-side one."""
        return tuple(r for r in self.hidden if not _among(r, self.kept_side))

    def admitted(self, rows: Sequence[R]) -> tuple[R, ...]:
        """The versions of `rows`, the pair's own, that the request's label scope admits:
        a write judges each it would remove as it judges the version it is served."""
        return tuple(r for r in rows if not _among(r, self.hidden))

    def hidden_of(self, rows: Sequence[R]) -> tuple[R, ...]:
        """The versions of `rows`, the pair's own, that the request's label scope does not
        admit: those `admitted` leaves out."""
        return tuple(r for r in rows if _among(r, self.hidden))


def _among[R](row: R, rows: Sequence[R]) -> bool:
    return any(row is r for r in rows)


def on_kept_side(row: Any, scope: LabelScope) -> bool:
    """Whether `row` is a kept version (`holds_kept`), decided by its label set id: one
    `scope.kept` holds for its shadow, whoever reads it. A pair reader makes `scope.kept`
    whole for the heads it splits first (`labels.with_capped_kept`), so this answers as
    `holds_kept` over the row's own entries does."""
    label = int(column(row, "label_set_id", 0) or 0)
    return bool(label) and label in scope.kept.get(str(column(row, "namespace") or ""), ())


def pair_of[R](
    rows: Sequence[R],
    scope: LabelScope,
    *,
    own_actor: str = "",
    table: str = "",
    person: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> Pair[R]:
    """Split a key's live versions by `label_scope.admits` under `per_item`: the served
    one is the admitted version with the highest `version`. `own_actor` and `table` admit
    the writer's own versions on a table whose rows carry their writer
    (`label_scope.OWN_ACTOR_COLUMNS`), for a write that revises or deletes them. A kept
    version (`on_kept_side`) is served only under a `per_item` mode other than `none`, and
    to a request with a `person` only when it is that person's (another person's kept
    version is no writer's own); admitted or not, it is never among `others`."""
    admitted: list[R] = []
    hidden: list[R] = []
    kept_side: list[R] = []
    for row in rows:
        ok = label_scope.admits(row, scope, own_actor=own_actor, table=table, per_item=per_item)
        if on_kept_side(row, scope):
            kept_side.append(row)
            ok = ok and per_item != Rows.NONE and _kept_for(row, person)
        (admitted if ok else hidden).append(row)
    return Pair(
        served=_newest(admitted),
        hidden=tuple(hidden),
        live=tuple(rows),
        kept=_newest(r for r in admitted if _among(r, kept_side)),
        shared=_newest(r for r in admitted if not _among(r, kept_side)),
        kept_side=tuple(kept_side),
    )


def _newest[R](rows: Iterable[R]) -> R | None:
    """The version of `rows` with the highest `version`; None for none."""
    return max(rows, key=lambda r: int(column(r, "version", 0) or 0), default=None)


def _kept_for(row: Any, person: str) -> bool:
    """Whether a kept version may be served to a request of `person` ('' for none, which
    leaves the judgement to the label scope): its kept entry names that person, or a
    writer identity, which the scope admits to that writer alone."""
    if not person:
        return True
    kept = [e for e in row_label(row)[0] if label_scope.is_kept_entry(e)]
    return any(label_scope.is_writer_entry(e) or person_of(e) == person.lower() for e in kept)


def labelled(label: RowLabel) -> bool:
    """Whether a row of `label` carries a label entry or a removal."""
    return bool(label[0] or label[1])


def holds_kept(row: Any) -> bool:
    """Whether a stored row is a kept version (`label_scope.holds_kept` over its label's
    entries, which a row carries): it sits beside the key's shared version and never
    replaces it, nor is replaced by it. A row's label set is of those entries, so a pair
    reader's `on_kept_side` answers the same."""
    return label_scope.holds_kept(row_label(row)[0])


def drops_kept(served: Any, row: Any) -> bool:
    """Whether `row`, a version written over `served`, leaves out a kept entry `served`'s
    label holds: a revision its person does not keep again, or one withheld for a writer
    identity in place of the person. Its readers are then no longer only those the kept
    label admitted."""
    kept = {e for e in row_label(served)[0] if label_scope.is_kept_entry(e)}
    return bool(kept - set(row_label(row)[0]))


def reads_links_wider(
    head: Any, row: Any, items: Mapping[int, Collection[ItemRef]] | None = None
) -> bool:
    """Whether `row`, a version a write stores in a derived shadow over `head`, a version
    of its id there or its key's head there (a deleted one too, whose label columns its
    tombstone carries; None for none), may serve its memory id's links to readers the turns
    they name were not read for. Either `row`'s label leaves out an entry, a removal or an
    item of `head`'s, so it admits readers `head`'s did not, or `head` holds another id, so
    the label `row`'s id was last stored under is not read here. A label's items are those
    of its label set (`items`, by label set id, none for 0): where its entries and
    removals do not decide and the two label sets differ, a label set `items` does not
    hold counts as one whose items are dropped (`items_asked`)."""
    if head is None:
        return False
    if str(column(head, "memory_id")) != str(column(row, "memory_id")):
        return True
    (held, removed), (entries, removals) = row_label(head), row_label(row)
    if set(held) - set(entries) or set(removed) - set(removals):
        return True
    was, now = _label_set(head), _label_set(row)
    if was == now:
        return False
    if items is None or (was and was not in items) or (now and now not in items):
        return True
    return bool(set(items.get(was, ())) - set(items.get(now, ())))


def items_asked(head: Any, row: Any) -> bool:
    """Whether `reads_links_wider` over `head` and `row` reads their label sets' items:
    both are of one id, `row` keeps every entry and removal of `head`'s, and their label
    sets differ."""
    if head is None or str(column(head, "memory_id")) != str(column(row, "memory_id")):
        return False
    (held, removed), (entries, removals) = row_label(head), row_label(row)
    if set(held) - set(entries) or set(removed) - set(removals):
        return False
    return _label_set(head) != _label_set(row)


def _label_set(row: Any) -> int:
    return int(column(row, "label_set_id", 0) or 0)


# A stored row's label as a read admits it: its label set's id and its removals, sorted.
LabelIds = tuple[int, tuple[str, ...]]


def label_ids(row: Any) -> LabelIds:
    """`row`'s `label_set_id` and `reach_removed` (a mapping or an object)."""
    removed = tuple(sorted({str(r) for r in column(row, "reach_removed") or ()}))
    return (int(column(row, "label_set_id", 0) or 0), removed)


def stands_for(head: Any, version: int, label: LabelIds | None) -> bool:
    """Whether `head`, a row's head in the derived shadow, still stands for the version a
    write stored of it there: that version, or another under the same label set and
    removals (`label`), which admit the same readers, so the turns stored beside the one
    are read as the other's. Without the stored version's label, that version alone."""
    if int(column(head, "version", 0) or 0) == version:
        return True
    return label is not None and label_ids(head) == label


def union(replaced: RowLabel, new: LabelSet) -> LabelSet:
    """`new` with the entries and removals of the version it replaces added: a revision
    keeps every namespace the replaced text came from, lapsed removals included. The
    writer's fields are `new`'s. The caller holds it to the width limit (`widened`)."""
    entries, removed = joined(replaced, (new.entries, new.reach_removed))
    if (entries, removed) == (new.entries, new.reach_removed):
        return new
    return dataclasses.replace(new, entries=entries, reach_removed=removed)


def stored_label(replaced: RowLabel, computed: LabelSet | None) -> LabelSet | None:
    """The label a keyed write stores over a served version of `replaced`: its computed
    label with `replaced` added (`union`). A write that computed none (a server-internal
    write) stores `replaced` itself when it names or drops a namespace, so a value built
    over labelled text reaches no reader the text did not. Only its entries and removals
    are stored: the write's audit row records the computed label alone."""
    if computed is not None:
        return union(replaced, computed)
    if not labelled(replaced):
        return None
    entries, removed = replaced
    return LabelSet(
        entries=entries,
        reach_removed=removed,
        writer_rule=NOT_COMPUTED,
        writer_kind=NOT_COMPUTED,
        checked=False,
    )


def set_id_of(label: LabelSet | None) -> int:
    """The label set a row of `label` is stored with (`LabelSet.label_set_id`), 0 for an
    unlabelled row."""
    return label.label_set_id if label is not None else 0


def refuse_labelled_copy(row: object, op: str, *, into: str | None) -> None:
    """Refuse `op`'s copy of `row` into `into` when the copy would be served wider than
    `row` is, or carry a removal out of its namespace (`label_scope.copy_widens`): the
    copy is stored in the destination itself, whose reads check no label set, and whose
    removal summary lists none of the row's removals, so a removal would never lapse
    there. `into` None: a store with no label columns, `memory.promote`'s. `derived_from_run`
    alone is no label: no read checks it."""
    if label_scope.copy_widens(row, into):
        raise LabelledCopyRefusedError(
            f"{op} refuses a memory written from reads of other namespaces or carrying a "
            "removal: it is served only to readers those namespaces allow, and a copy "
            "elsewhere carries no such check."
        )


# --- Derived rows --------------------------------------------------------------------


def derivable[R: Mapping[str, Any]](rows: Sequence[R], *, gated: bool) -> tuple[list[R], int]:
    """The rows a derivation may read, and how many it left out. A shadow row, or any row
    carrying a label set, never feeds a derivation: the derived row would serve its content
    under no label. Before every live build carries a derived row's removals (`gated`,
    `label_scope.DERIVED_LABEL_MIGRATION`), neither does a row carrying removals, which an
    older build's rewrite of the derived row would drop. Each row holds `namespace`,
    `label_set_id` and `reach_removed`: a read that left one out raises KeyError, never
    feeds a row of unknown label to a model."""
    kept = [
        r
        for r in rows
        if not naming.is_shadow(str(r["namespace"]))
        and int(r["label_set_id"]) == 0
        and (gated or not r["reach_removed"])
    ]
    return kept, len(rows) - len(kept)


def removals_of(rows: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    """The removals a row derived from `rows` carries: every `reach_removed` entry of any
    of them, sorted. Each row holds the column, as `derivable` reads it."""
    return tuple(sorted({str(e) for r in rows for e in r["reach_removed"] or ()}))


def stale_entry(entries: Iterable[str], incarnations: Mapping[str, int]) -> str:
    """The first of a row's label or removal `entries` that names a namespace at another
    incarnation than `incarnations` holds for it (one erased since, or one `incarnations`
    does not name), '' for none. No reader holds such an entry, so its row is read by no
    one (`label_scope.lapsed`). A person entry names no namespace."""
    for entry in entries:
        if is_person_entry(entry):
            continue
        namespace, incarnation, _ = label_scope.removal_parts(entry)
        if incarnations.get(namespace) != incarnation:
            return entry
    return ""


def remap_entries(entries: Iterable[str], holders: Mapping[str, str]) -> tuple[str, ...]:
    """Label or removal entries moved to another deployment's names: an entry whose holder
    (`<ns>#<incarnation>`, with or without its `:<rule>`) is a key of `holders` names the
    holder it maps to there, with its rule kept; any other entry, a person entry included,
    is kept as it is. Sorted, each once."""
    out: set[str] = set()
    for entry in entries:
        if is_person_entry(entry):
            out.add(entry)
            continue
        namespace, incarnation, rule = label_scope.removal_parts(entry)
        moved = holders.get(f"{namespace}#{incarnation}")
        out.add(f"{moved}:{rule}" if moved and rule else moved or entry)
    return tuple(sorted(out))


# The kinds of row a declassification rewrites, one per labelled table it holds a writer
# for: a memory row, a working-memory block and a document.
ItemKind = Literal["memory", "working_memory", "document"]
# The longest title a declassification's or a labelled list's answer carries.
TITLE_MAX: Final = 200  # not a setting: the answer's bound, which the statements cut titles to


def declassified(
    entries: Sequence[str],
    removed: Sequence[str],
    drop: Collection[str],
    *,
    drop_items: bool = False,
) -> RowLabel:
    """A row's label with the namespaces of `drop` (`<namespace>#<incarnation>` entries)
    taken out: each label entry `drop` holds, and each removal whose holder
    (`<namespace>#<incarnation>` of `<namespace>#<incarnation>:<rule>`) it holds. A person
    entry is never dropped, and an entry of another incarnation stays. With `drop_items`
    (a disclosure), the kept entry its items made the row's goes too: the caller stores
    the label without its item set."""
    kept = {
        e
        for e in entries
        if (is_person_entry(e) or e not in drop)
        and not (drop_items and label_scope.is_kept_entry(e))
    }
    left = {r for r in removed if r.rpartition(":")[0] not in drop}
    return tuple(sorted(kept)), tuple(sorted(left))


def disclosed_label(label: LabelSet) -> LabelSet:
    """`label` as a disclosure stores it: its namespace entries and removals, with neither
    its item set nor a kept entry (`declassified` with `drop_items`)."""
    entries, removed = declassified(label.entries, label.reach_removed, (), drop_items=True)
    return LabelSet(
        entries=entries,
        reach_removed=removed,
        writer_rule=label.writer_rule,
        writer_kind=label.writer_kind,
        derived_from_run=label.derived_from_run,
        checked=label.checked,
    )


def disclosed_by_person(
    entries: Sequence[str], removed: Sequence[str] = (), *, derived_from_run: str = ""
) -> LabelSet:
    """The label a disclosure stores a row of the label `entries` and the removals `removed`
    under, written by a person (`disclosed_label`): a kept row's copy's
    (`disclosure.copy_label`), and a labelled row's rewritten in place, which keeps the
    row's run (`declassify.drop_items_label`)."""
    return disclosed_label(
        LabelSet(
            tuple(entries), tuple(removed), "person", "person", derived_from_run=derived_from_run
        )
    )

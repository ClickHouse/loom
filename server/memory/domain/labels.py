"""Who writes, for the labels a write carries (docs/architecture/labels.md).

A request is written by a bot or by a person (`writer_of`), and belongs to one run family:
the subject whose runs its reads may join (`principal_of`). A bot that holds a person's
delegation, or a trusted caller acting for a person, reads in the bot's family; a person's
own token, a personal agent's and a public client's read in the person's. The rule reads
the token's verified claims only (`Claims`): the app layer copies them out of the request's
authorization, with the person behind the credential, so this module stays pure.

A run's reads are recorded under its run key (`run_key`), and a bot's also under the key
of the token it read with (`token_run_key`): a write of the bot outside any run is
labelled from what that token read for the same delegator and audience.

A write's label is computed from what the app layer gathered (`Evidence`) and what holds
for its target (`TargetFacts`) by `compute`: the entries a reader of the row must hold,
the namespaces the removal rules dropped, or the refusal when no label can be computed.

A key has one current version across a target and its shadow: `pair_of` splits a key's
live versions under both names into the one a request is served and the rest, and a
revision stores the `union` of the label it replaces and its own.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal

from server.core import label_scope, set_ids
from server.core.label_scope import LabelScope, RemovalRule
from server.core.label_scope import is_person_entry as is_person_entry
from server.core.principals import SERVICE_ACCOUNT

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
BOT_KINDS: Final = frozenset({"registered_bot", "agent", "service_account", "minted", "workload"})
PERSON_KINDS: Final = frozenset({"person", "personal_agent", "public_client"})


@dataclass(frozen=True, slots=True)
class Claims:
    """What the writer rule reads of a request's token. `person` is the person behind the
    credential (a sign-in, a personal token, a root user token; '' for any other);
    `bot_flagged` whether the token carries a registered bot's flags; `public_client`
    whether a delegation's client is a public client."""

    subject: str
    token_id: str = ""
    act: str = ""
    impersonated_by: str = ""
    is_service_account: bool = False
    creator: str = ""
    reads_as_creator: bool = False
    bot_flagged: bool = False
    person: str = ""
    public_client: bool = False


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
        if not self.family.startswith(SERVICE_ACCOUNT):
            return ""
        return self.family.removeprefix(SERVICE_ACCOUNT).partition(":")[0]


def writer_of(claims: Claims | None) -> tuple[WriterRule, WriterKind]:
    """The writer rule and kind of a request; first match wins. With auth off every
    request is the one person's."""
    if claims is None:
        return "person", "person"
    if claims.act:
        # A delegation token: the bot reads as the person, unless the client is a public
        # client, which acts for the person it signed in.
        return ("person", "public_client") if claims.public_client else ("bot", "registered_bot")
    if claims.impersonated_by:
        # A trusted caller acting for a person follows the bot rules.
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

Declaration = Literal["", "external"]
RefusalReason = Literal["derived_from_mirror", "label_too_wide", "derivation_required"]


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a write's label is computed from, each as label entries ('<ns>#<inc>'): the
    request run and its parent chain (`run`, only when the run is in the writer's family);
    a bot's token run for the write's delegator and audience (`token_run`); a cited run
    (`cited_run`, accepted when `cited`); the entries the readable `derived_from` items
    contribute; and the declared `labels` (`declared`, sent when `labels_given`, `[]`
    included)."""

    run: tuple[str, ...] = ()
    run_recorded: bool = False
    token_run: tuple[str, ...] = ()
    token_recorded: bool = False
    cited_run: tuple[str, ...] = ()
    cited: bool = False
    derived_from: tuple[str, ...] = ()
    derived_from_given: bool = False
    declared: tuple[str, ...] = ()
    labels_given: bool = False


@dataclass(frozen=True, slots=True)
class TargetFacts:
    """What holds now for the target of a write: its default label, whether the public
    reaches it, the input namespaces granted to the public, those granted to everyone in
    the org with the removal rule each takes (`everyone` or `org_readable`), the input
    namespaces that are access mirrors, and the person writer's own personal collection
    ('' for any other writer)."""

    namespace: str
    default_label: frozenset[str] = frozenset()
    public_reachable: bool = False
    granted_public: frozenset[str] = frozenset()
    granted_everyone: Mapping[str, RemovalRule] = field(
        default_factory=lambda: MappingProxyType({})
    )
    mirrors: frozenset[str] = frozenset()
    personal_collection: str = ""


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a write's label cannot be computed or stored: the wire reason, the namespaces
    the writer read or declared that it names, and for `label_too_wide` its cause."""

    reason: RefusalReason
    namespaces: tuple[str, ...] = ()
    cause: str = ""


@dataclass(frozen=True, slots=True)
class LabelSet:
    """A write's label: the entries a reader must hold, the removal entries
    ('<ns>#<inc>:<rule>') of what the removal rules dropped, the writer rule and kind, the
    declaration it rests on (`external` for content from outside Loom), whether it was
    computed (`checked`; false with `unchecked_reason` when the write is stored without
    one), and the run it cites."""

    entries: tuple[str, ...]
    reach_removed: tuple[str, ...]
    writer_rule: WriterRule
    writer_kind: WriterKind
    declaration: Declaration = ""
    checked: bool = True
    unchecked_reason: str = ""
    derived_from_run: str = ""

    @property
    def label_set_id(self) -> int:
        """The id of the entries (`set_ids.set_id`); 0 when there is none."""
        return set_ids.set_id(self.entries)

    @property
    def names(self) -> tuple[str, ...]:
        """The entries' namespaces, as a reply names them (`input_namespaces`)."""
        return tuple(sorted({ns_of(e) for e in self.entries}))


def ns_of(entry: str) -> str:
    """The namespace of a label entry ('<ns>' of '<ns>#<inc>'); a person entry whole."""
    if is_person_entry(entry):
        return entry
    head, sep, _ = entry.rpartition("#")
    return head if sep else entry


def compute(
    ev: Evidence,
    t: TargetFacts,
    rule: WriterRule,
    kind: WriterKind,
    *,
    max_namespaces: int,
) -> LabelSet | Refusal:
    """A write's label, or the first refusal that applies: a mirror in what it read, a
    label wider than `max_namespaces` after the removals, or a bot's write that declares
    no derivation (or declares content from outside Loom after reading some)."""
    # A bot's token run counts only when its run and chain recorded nothing. A person's
    # run is not read: the person's own reach stands in for it.
    base = (ev.run if ev.run_recorded else ev.token_run) if rule == "bot" else ()
    gathered = {*base, *ev.derived_from, *ev.cited_run, *ev.declared}
    # A mirror's items each have their own readers: never removed, never stored.
    mirrors = sorted({ns_of(e) for e in gathered if ns_of(e) in t.mirrors})
    if mirrors:
        return Refusal("derived_from_mirror", tuple(mirrors))
    entries, removed = _removals(gathered, t, rule)
    if len(entries) > max_namespaces:
        names = tuple(sorted(ns_of(e) for e in entries))
        return Refusal("label_too_wide", names, cause="width")
    declaration: Declaration = ""
    if rule == "bot":
        if ev.labels_given and not ev.declared:
            # `labels: []` declares content from outside Loom: what the run read refuses it.
            outside = sorted({ns_of(e) for e in (*ev.run, *ev.token_run)} - {t.namespace})
            if outside:
                return Refusal("derivation_required", tuple(outside))
            declaration = "external"
        elif not ev.run_recorded and not ev.token_recorded:
            if not (ev.labels_given or ev.derived_from_given or ev.cited):
                return Refusal("derivation_required")
            if not entries:
                declaration = "external"
    return LabelSet(tuple(entries), tuple(sorted(removed)), rule, kind, declaration=declaration)


def _removals(gathered: set[str], t: TargetFacts, rule: WriterRule) -> tuple[list[str], list[str]]:
    """The entries a reader must hold, and the removal entries of those every reader of the
    target reaches anyway: the target itself, a person's own personal collection, the
    target's default label, what the public reaches, and what everyone in the org reaches
    when the public does not reach the target."""
    entries: list[str] = []
    removed: list[str] = []
    for e in sorted(gathered):
        n = ns_of(e)
        if n == t.namespace or (rule == "person" and n == t.personal_collection):
            continue
        if n in t.default_label:
            removed.append(f"{e}:default_label")
        elif n in t.granted_public:
            removed.append(f"{e}:public")
        elif not t.public_reachable and n in t.granted_everyone:
            removed.append(f"{e}:{t.granted_everyone[n]}")
        else:
            entries.append(e)
    return entries, removed


# --- One current version per key --------------------------------------------------------

# A stored row's label: its entries (`input_namespaces`) and its removals (`reach_removed`).
RowLabel = tuple[tuple[str, ...], tuple[str, ...]]
# The label of a target row that names and drops no namespace.
UNLABELLED: Final[RowLabel] = ((), ())


def _column(row: Any, name: str, default: Any = None) -> Any:
    return row.get(name, default) if isinstance(row, Mapping) else getattr(row, name, default)


def row_label(row: Any) -> RowLabel:
    """The label a stored row carries (a mapping or an object with the columns as
    attributes): `((), ())` for a row of a target that dropped no namespace."""
    return (
        tuple(sorted({str(e) for e in _column(row, "input_namespaces") or ()})),
        tuple(sorted({str(e) for e in _column(row, "reach_removed") or ()})),
    )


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
    alone, and a hidden version is never compared, inherited, counted or named."""

    served: R | None
    hidden: tuple[R, ...]
    live: tuple[R, ...]

    def others(self, kept: Any) -> tuple[R, ...]:
        """Every live version under another name than `kept`, a stored row or one of the
        pair's: what a keyed write tombstones once `kept` is stored (a version under the
        same name is the one `kept` replaces)."""
        name = _column(kept, "namespace")
        return tuple(r for r in self.live if _column(r, "namespace") != name)


def pair_of[R](
    rows: Sequence[R], scope: LabelScope, *, own_actor: str = "", table: str = ""
) -> Pair[R]:
    """Split a key's live versions by `label_scope.admits`: the served one is the admitted
    version with the highest `version`. `own_actor` and `table` admit the writer's own
    versions on a table whose rows carry their writer (`label_scope.OWN_ACTOR_COLUMNS`),
    for a write that revises or deletes them."""
    admitted: list[R] = []
    hidden: list[R] = []
    for row in rows:
        ok = label_scope.admits(row, scope, own_actor=own_actor, table=table)
        (admitted if ok else hidden).append(row)
    served = max(admitted, key=lambda r: int(_column(r, "version", 0) or 0), default=None)
    return Pair(served=served, hidden=tuple(hidden), live=tuple(rows))


def labelled(label: RowLabel) -> bool:
    """Whether a row of `label` carries a label entry or a removal."""
    return bool(label[0] or label[1])


def union(replaced: RowLabel, new: LabelSet) -> LabelSet:
    """`new` with the entries and removals of the version it replaces added: a revision
    keeps every namespace the replaced text came from, lapsed removals included."""
    entries, removed = joined(replaced, (new.entries, new.reach_removed))
    if (entries, removed) == (new.entries, new.reach_removed):
        return new
    return dataclasses.replace(new, entries=entries, reach_removed=removed)


def stored_label(replaced: RowLabel, computed: LabelSet | None) -> LabelSet | None:
    """The label a keyed write stores over a served version of `replaced`: its computed
    label with `replaced` added (`union`). A write that computed none (a server-internal
    write) stores `replaced` itself when it names or drops a namespace, so a value built
    over labelled text reaches no reader the text did not; its writer fields are unused,
    as such a write notes and audits no label."""
    if computed is not None:
        return union(replaced, computed)
    if not labelled(replaced):
        return None
    entries, removed = replaced
    return LabelSet(
        entries=entries,
        reach_removed=removed,
        writer_rule="person",
        writer_kind="person",
        checked=False,
    )

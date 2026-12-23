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
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from server.core import set_ids
from server.core.label_scope import RemovalRule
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
        """The registered name of the bot whose family this is; '' for none."""
        return bot_name_of(self.family)


def bot_name_of(family: str) -> str:
    """The registered name of the bot a run family is (`x` for `sa:x` and its agents
    `sa:x:<agent>`); '' for a family that is no bot."""
    if not family.startswith(SERVICE_ACCOUNT):
        return ""
    return family.removeprefix(SERVICE_ACCOUNT).partition(":")[0]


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
    included), of which `unread` are those of namespaces the writer does not read."""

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
    unread: tuple[str, ...] = ()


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
    one), and the run and items it cites (`memory:<ns>/<key>`, `knowledge:<ns>/<uri>`),
    which the write's audit row keeps."""

    entries: tuple[str, ...]
    reach_removed: tuple[str, ...]
    writer_rule: WriterRule
    writer_kind: WriterKind
    declaration: Declaration = ""
    checked: bool = True
    unchecked_reason: str = ""
    derived_from_run: str = ""
    derived_from: tuple[str, ...] = ()

    @property
    def label_set_id(self) -> int:
        """The id of the entries (`set_ids.set_id`); 0 when there is none."""
        return set_ids.set_id(self.entries)

    @property
    def names(self) -> tuple[str, ...]:
        """The namespaces of the entries, sorted, as a refusal or an answer names them."""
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
    label that names more than `max_namespaces` namespaces after the removals, or a bot's
    write that declares no derivation (or declares content from outside Loom after reading
    some)."""
    # A bot's token run counts only when its run and chain recorded nothing. A person's
    # run is not read: the person's own reach stands in for it.
    base = (ev.run if ev.run_recorded else ev.token_run) if rule == "bot" else ()
    gathered = {*base, *ev.derived_from, *ev.cited_run, *ev.declared}
    # A mirror's items each have their own readers: never removed, never stored.
    mirrors = sorted({ns_of(e) for e in gathered if ns_of(e) in t.mirrors})
    if mirrors:
        return Refusal("derived_from_mirror", tuple(mirrors))
    entries, removed = _removals(gathered, t, rule, frozenset(ev.unread))
    names = sorted({ns_of(e) for e in entries})
    if len(names) > max_namespaces:
        return Refusal("label_too_wide", tuple(names), cause="width")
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
        n = ns_of(e)
        if n == t.namespace or (rule == "person" and n == t.personal_collection):
            continue
        if e in unread:
            entries.append(e)
        elif n in t.default_label:
            removed.append(f"{e}:default_label")
        elif n in t.granted_public:
            removed.append(f"{e}:public")
        elif not t.public_reachable and n in t.granted_everyone:
            removed.append(f"{e}:{t.granted_everyone[n]}")
        else:
            entries.append(e)
    return entries, removed

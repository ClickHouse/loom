"""Reference extractors (docs/architecture/links.md#reference-extractors): a source
profile's reference rules run over each stored item's title and body, and each accepted
match becomes link and mention assertions of the item.

A profile's entries resolve to the extractors it runs
(`source_profile.extractor_specs`): Loom's defaults by id at their shipped version, and
inline rules. An item's own container and number come from its address through the
profile's container rule (`item_facts`), so a bare
reference resolves in the item's container and a range validator reads the container's
highest known number. `contribute` runs the extractors with a link or mention output in
profile order over one item, sharing its match limit and scan budget, applies the trust
policy to each match, and counts every candidate it does not assert, per item and per
extractor. `key_matches` runs the same scan over the body for the extractors with a key
output, which share a limit, budget and reads of their own, and the write path stores
what it finds as the chunks' exact keys. A deployment's rules read at most
DEPLOYMENT_SCAN_CHARS of each item in each. Pure: no I/O, no settings, no logging; the
compiled rules, the container rule and the known numbers are read before and passed in,
so a wave may run in a worker thread.
"""

from __future__ import annotations

import contextlib
import functools
import string
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.errors import ValidationError
from server.knowledge.domain import reference_rules, source_fields, trust_policy
from server.knowledge.domain.addresses import entity_address, holds_contact, is_person_address
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    Contribution,
    DeriveInput,
    ExtractorCount,
    LinkAssertion,
    extractor_asserter,
    extractor_versions,
)
from server.knowledge.domain.reference_rules import (
    Compiled,
    Match,
    MatchContext,
    OutputHit,
    Prepared,
    Reads,
    ReferenceRule,
    Seen,
)
from server.knowledge.domain.source_profile import ExtractorOrigin, ExtractorSpec, TrustEntry

TextField = Literal["title", "body"]
# not a setting: the characters of a field a preview shows each side of a match
PREVIEW_CONTEXT_CHARS: Final = 60
# The container rule's group that holds an item's own number.
NUMBER_GROUP: Final = "number"
MENTION_RELATION: Final = "mentions"
CONTAINER_FIELD: Final = "profile.container"
_FIELDS: Final[tuple[TextField, ...]] = ("title", "body")
# The count of an item's extractors whose scan stopped at the item's scan budget, or at
# the characters a deployment's rules may read of it, so the rest went unread; per
# extractor, the items it read in part (`ExtractorCount.read_in_part`).
READ_IN_PART: Final = "read_in_part"
# not a setting: the characters a deployment's extractors read of one item in all, the
# text each scans and each candidate's exclusion windows. A rule within every compile
# bound may read about 14 s per MiB (docs/architecture/links.md#linear-time), so this
# holds one item's scans by such rules to about a tenth of a second, and a preview's
# 200 items to about 22 s. Loom's own rules are measured within the linear-time bound
# and read every item whole.
DEPLOYMENT_SCAN_CHARS: Final = 8_192
# The counts of an item's key candidates in a hidden passage, of its key matches past
# its limit, and of its extractors with a key output whose scan stopped short, at its
# scan budget or its reads: none gives a key.
KEY_HIDDEN: Final = "key_hidden"
KEY_CAPPED: Final = "key_capped"
KEY_READ_IN_PART: Final = "key_read_in_part"


@dataclass(frozen=True, slots=True)
class CompiledExtractor:
    """An extractor with its compiled rule, compiled before the derive's contributors run
    and passed to them."""

    spec: ExtractorSpec
    compiled: Compiled

    @property
    def id(self) -> str:
        return self.spec.rule.id

    @property
    def version(self) -> int:
        return self.spec.rule.version

    @property
    def origin(self) -> ExtractorOrigin:
        return self.spec.origin

    @property
    def emits_keys(self) -> bool:
        return self.spec.emits_keys

    @property
    def asserts(self) -> bool:
        return self.spec.asserts

    def asserter(self, source_key: str) -> str:
        """`extractor:<source key>/<id>@<version>`, whatever the origin."""
        return extractor_asserter(source_key, self.id, self.version)


@dataclass(frozen=True, slots=True)
class MatchNote:
    """What a preview shows of one match; never stored."""

    extractor: str  # the extractor's label
    field: TextField
    span: tuple[int, int]  # characters of the field
    text: str  # at most `reference_rules.CAPTURE_CHARS_MAX` characters
    before: str  # up to PREVIEW_CONTEXT_CHARS of the field before the span
    after: str  # and after it
    address: str  # the first end it asserted; '' when it asserted none
    outcome: str  # "accepted" or the reason it was not asserted


@dataclass(frozen=True, slots=True)
class KeyMatch:
    """One key output of an accepted match in an item's body: its key kind, the capture
    as the rule casefolds it, and the reference's characters in the body."""

    kind: str
    value: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """A profile's container rule, compiled: its pattern, the container fields (its named
    groups but `number`, in pattern order), the group index of `number` (0 without one)
    and the prefix template, as (literal, field) parts."""

    regex: Any | None
    order: tuple[str, ...] = ()
    number_group: int = 0
    prefix: tuple[tuple[str, str], ...] = ()

    @property
    def fields(self) -> frozenset[str]:
        return frozenset(self.order)

    def read(self, address: str) -> tuple[dict[str, str], int | None]:
        """The container fields the pattern reads from `address` that have a value, in
        order, and the item's own number; ({}, None) where the pattern finds nothing."""
        if self.regex is None or not (m := self.regex.search(address)):
            return {}, None
        values = {f: v for f in self.order if (v := m.group(f))}
        n = m.group(NUMBER_GROUP) if self.number_group else None
        return values, int(n) if n and n.isascii() and n.isdigit() else None

    def prefix_of(self, values: Mapping[str, str]) -> str:
        """The prefix filled with `values`; '' when one of its fields has no value."""
        out: list[str] = []
        for literal, name in self.prefix:
            if name and not values.get(name):
                return ""
            out += (literal, values.get(name, "") if name else "")
        return "".join(out)


NO_CONTAINER: Final = ContainerSpec(None)


@dataclass(frozen=True, slots=True)
class ItemFacts:
    """What the extractors read of one item besides its text."""

    kind: str  # the source kind the sync recorded
    owner_address: str
    title: str
    body: str
    author: str  # case-folded
    container: Mapping[str, str]  # the container fields that have a value, in order
    highest_known: int | None


def _container_refused(part: str, text: str, reason: str) -> ValidationError:
    where = f"{CONTAINER_FIELD}.{part}"
    return ValidationError(f"{where}: {text}", reason=reason, field=where)


@functools.lru_cache(maxsize=64)
def container_of(pattern: str, prefix: str) -> ContainerSpec:
    """A container rule compiled, cached by its two texts (thread-safe, so a worker thread
    may compile through it). ValidationError (422) naming `profile.container.pattern`
    as `reference_rules.compile_pattern` refuses a pattern, `container_invalid` for one
    that names no container field, and `template_field` for a prefix whose placeholder is
    not one."""
    regex = reference_rules.compile_pattern(pattern, where=f"{CONTAINER_FIELD}.pattern")
    index: Mapping[str, int] = regex.groupindex
    order = tuple(sorted((g for g in index if g != NUMBER_GROUP), key=index.__getitem__))
    if not order:
        raise _container_refused(
            "pattern",
            "names no group; name the container's fields, as (?P<owner>...)",
            "container_invalid",
        )
    try:
        parsed = list(string.Formatter().parse(prefix))
    except ValueError:
        raise _container_refused("prefix", "has an unmatched brace", "template_field") from None
    parts: list[tuple[str, str]] = []
    for literal, name, spec, conversion in parsed:
        if name is not None and (spec or conversion or name not in order):
            raise _container_refused(
                "prefix", f"{{{name}}} is not a named group of the pattern", "template_field"
            )
        parts.append((literal, name or ""))
    return ContainerSpec(regex, order, index.get(NUMBER_GROUP, 0), tuple(parts))


def reused_version(
    before: Sequence[ExtractorSpec],
    after: Sequence[ExtractorSpec],
    audited: Collection[tuple[str, int]],
) -> ExtractorSpec | None:
    """The first of `after` whose id and version name another rule than they did, since
    a version's links and audit labels are told apart by those alone: one `before` runs
    with other text, or an inline rule `before` does not run whose id and version hold
    audit rows (`audited`). None when each names the rule it named. A shipped rule is not
    checked against `audited`: an apply retires an inline version's rows when it stops
    running it (`stopped_inline`), so the rows left at a shipped id and version are that
    shipped rule's own."""
    ran = {(s.rule.id, s.rule.version): s.rule_json for s in before}
    for s in after:
        at = (s.rule.id, s.rule.version)
        if (was := ran.get(at)) is not None:
            if was != s.rule_json:
                return s
        elif s.origin == "deployment" and at in audited:
            return s
    return None


def stopped_inline(
    before: Sequence[ExtractorSpec], after: Sequence[ExtractorSpec]
) -> list[tuple[str, int]]:
    """The id and version of each inline rule `before` runs that `after` runs at neither
    origin: an apply retires their audit rows, so no rule that takes one later, a shipped
    rule of a later release included, reads the inline rule's labels."""
    runs = {(s.rule.id, s.rule.version) for s in after}
    return [
        at
        for s in before
        if s.origin == "deployment" and (at := (s.rule.id, s.rule.version)) not in runs
    ]


def item_facts(inp: DeriveInput, container: ContainerSpec) -> ItemFacts:
    """The item's kind, author and texts, and its container read from its address: the
    container fields the rule's pattern finds there, and the highest number known in the
    container, the larger of the item's own and the stored highest under its prefix
    (`DeriveInput.known_numbers`); None when neither is known."""
    values, own = container.read(inp.owner_address)
    prefix = container.prefix_of(values) if values else ""
    known = inp.known_numbers.get(prefix) if prefix else None
    highest = None if own is None and known is None else max(own or 0, known or 0)
    author = inp.metadata.get(source_fields.AUTHOR_KEY)
    return ItemFacts(
        kind=source_fields.origin_kind(inp.metadata),
        owner_address=inp.owner_address,
        title=inp.title,
        body=inp.text,
        author=str(author or "").casefold(),
        container=values,
        highest_known=highest,
    )


def highest_numbers(container: ContainerSpec, owners: Iterable[str]) -> dict[str, int]:
    """The highest own number of `owners`, items' canonical addresses, under each
    container prefix they fill: what a preview's range check reads, from items its caller
    may read and no others."""
    out: dict[str, int] = {}
    for owner in owners:
        values, own = container.read(owner)
        if own and values and (prefix := container.prefix_of(values)):
            out[prefix] = max(out.get(prefix, 0), own)
    return out


def mention_address(kind: str, value: str) -> tuple[str | None, str]:
    """A mention's end, `entity:<kind>/<value>`, and '' (`addresses.entity_address`), or
    None and why it names none: `contact_dropped` for a contact, so no address holds one
    in clear, `address_invalid` for any other key no entity address takes (an empty
    capture, a leading `/`, a control character, past the key bound). Never raises: a
    capture is expected data, and one refused drops that mention alone."""
    try:
        return entity_address(kind, value), ""
    except ValueError as e:
        return None, "contact_dropped" if e.args == ("contact_in_clear",) else "address_invalid"


def output_end(o: OutputHit, m: Match) -> tuple[str | None, str]:
    """The end a link or mention output of an accepted match names, and '', or None and
    why it names none: a link's address that holds a contact is dropped
    (`contact_dropped`), and a mention's as `mention_address` drops it."""
    if o.type == "link":
        return (None, "contact_dropped") if holds_contact(m.address) else (m.address, "")
    return mention_address(o.entity_kind, o.value)


def _applies(rule: ReferenceRule, facts: ItemFacts) -> bool:
    """Whether the rule's kind and author filters admit the item."""
    applies = rule.applies_to
    if applies.kinds and facts.kind not in applies.kinds:
        return False
    return not applies.authors or facts.author in {a.casefold() for a in applies.authors}


def _spans(
    prepared: Prepared, fld: TextField, sections: Sequence[str]
) -> Sequence[tuple[int, int] | None]:
    """The spans of a field one extractor scans, in text order: each section of the body
    that `sections` names, else the whole field, and none of an empty one."""
    if sections and fld == "body":
        return reference_rules.section_spans(prepared, sections)
    return [None] if prepared.text else []


def key_matches(
    facts: ItemFacts,
    specs: Sequence[CompiledExtractor],
    *,
    limit: int,
    hidden: Iterable[tuple[int, int]] = (),
) -> tuple[list[KeyMatch], Counter[str]]:
    """The key outputs of `specs` in the item's body, as `contribute` scans it: the
    extractors with a key output, in profile order, each under its kind, author and
    section filters and matching a reference once over the body's sections, sharing
    among them the item's `limit` of distinct matches, a scan budget and, for a
    deployment's rules, DEPLOYMENT_SCAN_CHARS of reads. The body alone: a key goes to
    the chunks that hold its span. A candidate that overlaps a passage the body hides
    (`hidden`: character ranges) gives no key and takes none of the limit, so a value it
    holds keys the chunk where it next shows. An extractor whose scan stops short reads
    nothing more of the body. One KeyMatch per key output of each accepted match, in
    each extractor's text order, and the counts of what gives none: the candidates in a
    hidden passage (`key_hidden`, counted before the exclusions, validators and repeats
    are checked), the matches past `limit` (`key_capped`) and the extractors whose scan
    stopped short (`key_read_in_part`)."""
    body = reference_rules.prepare(facts.body)
    budget = reference_rules.Budget.for_item(limit)
    shared = Reads(DEPLOYMENT_SCAN_CHARS)  # a deployment's rules'
    passages = reference_rules.disjoint(hidden)
    out: list[KeyMatch] = []
    dropped: Counter[str] = Counter()
    for ce in specs:
        rule = ce.spec.rule
        if not ce.emits_keys or "body" not in rule.applies_to.fields or not _applies(rule, facts):
            continue
        reads = shared if ce.origin == "deployment" else None
        seen: Seen = set()
        for within in _spans(body, "body", rule.applies_to.sections):
            if reads is not None and not reads.chars:  # its scan would stop at once
                dropped[KEY_READ_IN_PART] += 1
                break
            ctx = MatchContext(
                container=facts.container,
                highest_known=facts.highest_known,
                within=within,
                hidden=passages,
            )
            r = reference_rules.match(ce.compiled, body, ctx, budget, reads=reads, seen=seen)
            if hid := r.counts["hidden"]:
                dropped[KEY_HIDDEN] += hid
            if capped := r.counts["capped"]:
                dropped[KEY_CAPPED] += capped
            for m in r.keys:
                start, end = m.span
                out += [KeyMatch(o.kind, o.value, start, end) for o in m.outputs if o.type == "key"]
            if r.saturated:
                dropped[KEY_READ_IN_PART] += 1
                break
    return out, dropped


def asserted_spans(
    facts: ItemFacts, ce: CompiledExtractor, *, limit: int
) -> dict[tuple[str, str], tuple[TextField, int, int]]:
    """Where one extractor's accepted matches assert each (relation, end) in the item, as
    `contribute` scans the item with this extractor alone: the first match of each, in
    field and text order, as its field and its characters there. What an audit shows of
    a link's evidence. Key outputs assert nothing and are skipped."""
    rule = ce.spec.rule
    out: dict[tuple[str, str], tuple[TextField, int, int]] = {}
    if not _applies(rule, facts):
        return out
    budget = reference_rules.Budget.for_item(limit)
    for fld in _FIELDS:
        if fld not in rule.applies_to.fields:
            continue
        prepared = reference_rules.prepare(facts.title if fld == "title" else facts.body)
        for within in _spans(prepared, fld, rule.applies_to.sections):
            ctx = MatchContext(
                container=facts.container, highest_known=facts.highest_known, within=within
            )
            for m in reference_rules.match(ce.compiled, prepared, ctx, budget).matches:
                for o in m.outputs:
                    to, _ = (None, "") if o.type == "key" else output_end(o, m)
                    if to is not None:
                        out.setdefault((o.relation or MENTION_RELATION, to), (fld, *m.span))
    return out


def contribute(
    inp: DeriveInput,
    facts: ItemFacts,
    specs: Sequence[CompiledExtractor],
    trust: Sequence[TrustEntry],
    *,
    limit: int,
    notes: int = 0,
    unloaded: Sequence[str] = (),
) -> Contribution:
    """The links and mentions `specs` assert of one item, from the item's address to each
    accepted match's address, or to the entity a mention names. The extractors run in
    profile order and share the item's `limit` of distinct matches and its scan budget,
    so the cap keeps earlier extractors' matches. Each match is `strong` where the trust
    policy names its origin (the extractor's rule id, its field, the item's container and
    author) and a lead elsewhere; the relation's authority class is settled later, once.
    An extractor reads its strong fields first and matches a reference once over the
    item's fields and sections, so a reference in the title and the body is asserted
    once, at the better authority. An end that names a person is dropped
    (`person_edges_off`) while `person_edges` is off. A key output asserts nothing, and
    an extractor whose outputs are all keys does not run, so its matches take none of
    the item's limit: the write path matches it (`key_matches`). Every candidate not
    asserted is counted by reason in `counts`, once plain and once under the extractor's
    label, and in its `ExtractorCount.dropped`. An extractor whose scan stops at the
    item's scan budget (`Budget.for_item`), or a deployment's rule at
    DEPLOYMENT_SCAN_CHARS, reads nothing more of the item: it is counted `read_in_part`
    once, plain and under its label in `counts` and in its `ExtractorCount.read_in_part`,
    and its asserter is `held`, since the references past the stop are unknown and the
    write removes none of its links. Every version of each id of `unloaded`, the
    extractors the profile names that this build does not run, is held too. With
    `notes`, a preview's, the first `notes` matches are kept as `MatchNote`s, each
    extractor's in field order, the title's first, and each field's in text order."""
    run = _Run(inp, facts, trust, limit=limit, notes=notes)
    for ce in specs:
        run.extractor(ce)
    run.hold(unloaded)
    return Contribution(
        links=tuple(run.links),
        counts=dict(run.counts),
        matches_dropped=sum(run.counts[r] for r in reference_rules.DROPS),
        extractors=run.per,
        held=frozenset(run.held),
        notes=tuple(run.kept),
    )


@dataclass(frozen=True, slots=True)
class _Scan:
    """One extractor's scan of one field: whose, of which text, the authority and trust
    entry its links take, and what the extractor's earlier scans of the item matched and
    asserted."""

    ce: CompiledExtractor
    label: str
    asserter: str
    tally: ExtractorCount
    field: TextField
    prepared: Prepared
    authority: Authority
    entry: str
    seen: Seen
    asserted: set[tuple[str, str]]  # (relation, end)


class _Run:
    """One item's extraction as `contribute` runs it: the item's shared budget and reads,
    and the links, counts, held asserters and notes its extractors make."""

    def __init__(
        self,
        inp: DeriveInput,
        facts: ItemFacts,
        trust: Sequence[TrustEntry],
        *,
        limit: int,
        notes: int,
    ) -> None:
        self.inp, self.facts, self.trust, self.notes = inp, facts, trust, notes
        self.texts = {
            "title": reference_rules.prepare(facts.title),
            "body": reference_rules.prepare(facts.body),
        }
        self.budget = reference_rules.Budget.for_item(limit)
        self.reads = Reads(DEPLOYMENT_SCAN_CHARS)  # a deployment's rules'
        self.people = inp.profile.profile.person_edges
        self.held: set[str] = set()
        self.links: list[LinkAssertion] = []
        self.counts: Counter[str] = Counter()
        self.per: dict[str, ExtractorCount] = {}
        self.kept: list[MatchNote] = []

    def drop(self, label: str, tally: ExtractorCount, reason: str, n: int = 1) -> None:
        self.counts[reason] += n
        self.counts[f"{label}:{reason}"] += n
        tally.dropped[reason] += n

    def hold(self, ids: Iterable[str]) -> None:
        """Hold every version's links of each extractor id of `ids`; an item with no
        source key holds none, since it has no extractor link."""
        for rule_id in ids:
            with contextlib.suppress(ValueError):
                self.held.add(extractor_versions(self.inp.item.source_name, rule_id))

    def extractor(self, ce: CompiledExtractor) -> None:
        """Run one extractor over the item's fields it applies to, its strong fields
        first, until a scan stops short."""
        rule = ce.spec.rule
        applies = rule.applies_to
        if not ce.asserts or not _applies(rule, self.facts):
            return
        label = ce.spec.label
        tally = self.per.setdefault(label, ExtractorCount())
        try:
            asserter = ce.asserter(self.inp.item.source_name)
        except ValueError:  # an item with no source key: nothing of its can be retracted
            self.drop(label, tally, "asserter_invalid")
            return
        # the strong fields first: a reference found in two is asserted at the better
        decided = sorted(
            ((fld, *self.authority(rule.id, fld)) for fld in _FIELDS if fld in applies.fields),
            key=lambda d: d[1] != Authority.STRONG,
        )
        seen: Seen = set()
        asserted: set[tuple[str, str]] = set()
        first = len(self.kept)
        for fld, authority, entry in decided:
            prepared = self.texts[fld]
            scan = _Scan(
                ce, label, asserter, tally, fld, prepared, authority, entry, seen, asserted
            )
            if not self.field(scan, applies.sections):
                break
        # a preview's notes: the first found, the strong field's first, shown in field order
        self.kept[first:] = sorted(
            self.kept[first:], key=lambda n: (_FIELDS.index(n.field), n.span)
        )

    def authority(self, rule_id: str, fld: TextField) -> tuple[Authority, str]:
        """The authority and trust entry the policy gives the rule's links of `fld`."""
        origin = trust_policy.origin_of(self.inp, rule=rule_id, field=fld)
        return trust_policy.decide(self.trust, origin)

    def field(self, scan: _Scan, sections: Sequence[str]) -> bool:
        """Scan one field, or each section of it that `sections` names, in text order;
        False once a scan stops short."""
        for within in _spans(scan.prepared, scan.field, sections):
            if not self.section(scan, within):
                return False
        return True

    def section(self, scan: _Scan, within: tuple[int, int] | None) -> bool:
        """One scan of a field, or of one section of it, neither empty: its counts, its
        links and, for a preview, its first notes in text order. A deployment's rule reads
        within the item's reads left, and with none left reads nothing, as its scan
        would stop at once. False when the scan stopped short (`cut_short`)."""
        reads = self.reads if scan.ce.origin == "deployment" else None
        if reads is not None and not reads.chars:
            self.cut_short(scan)
            return False
        facts = self.facts
        ctx = MatchContext(
            container=facts.container, highest_known=facts.highest_known, within=within
        )
        r = reference_rules.match(
            scan.ce.compiled, scan.prepared, ctx, self.budget, reads=reads, seen=scan.seen
        )
        if r.saturated:
            self.cut_short(scan)
        scan.tally.matched += r.counts["matched"]
        for reason in reference_rules.REASONS:
            if n := r.counts[reason]:
                self.drop(scan.label, scan.tally, reason, n)
        if n := r.counts["range_unchecked"]:
            self.counts["range_unchecked"] += n
        # each match with its outcome and the address a preview shows
        shown = [(m, *self.outputs(scan, m)) for m in r.matches]
        if len(self.kept) < self.notes:
            shown += [
                (m, m.outcome, "" if holds_contact(m.address) else m.address) for m in r.sample
            ]
            shown.sort(key=lambda s: s[0].span)
            self.kept += [
                _note(scan.label, scan.field, scan.prepared.text, m, o, a)
                for m, o, a in shown[: self.notes - len(self.kept)]
            ]
        return not r.saturated

    def cut_short(self, scan: _Scan) -> None:
        """Count the extractor read in part and hold its asserter: the references past
        the stop are unknown, so the write removes none of its links. Once an item, since
        the extractor reads nothing more of it."""
        self.held.add(scan.asserter)
        self.counts[READ_IN_PART] += 1
        self.counts[f"{scan.label}:{READ_IN_PART}"] += 1
        scan.tally.read_in_part += 1

    def outputs(self, scan: _Scan, m: Match) -> tuple[str, str]:
        """Assert one accepted match's link and mention outputs, each (relation, end)
        once an extractor. Its outcome, `accepted` or why it asserted nothing, and the
        first end it asserted ('' for none)."""
        outcome, shown = "", ""
        for o in m.outputs:
            if o.type == "key":
                continue
            to, why = output_end(o, m)
            if to is not None and not self.people and is_person_address(to):
                to, why = None, "person_edges_off"
            if to is None:
                self.drop(scan.label, scan.tally, why)
                outcome = outcome or why
                continue
            relation = o.relation or MENTION_RELATION
            outcome, shown = "accepted", shown or to
            if (relation, to) in scan.asserted:
                continue
            scan.asserted.add((relation, to))
            self.links.append(
                LinkAssertion(
                    relation=relation,
                    from_address=self.facts.owner_address,
                    to_address=to,
                    basis=Basis.STATED,
                    authority=scan.authority,
                    asserter=scan.asserter,
                    authority_rule=scan.entry,
                )
            )
            scan.tally.linked += 1
        return outcome, shown


def _note(label: str, fld: TextField, text: str, m: Match, outcome: str, address: str) -> MatchNote:
    start, end = m.span
    return MatchNote(
        extractor=label,
        field=fld,
        span=m.span,
        text=m.text,
        before=text[max(0, start - PREVIEW_CONTEXT_CHARS) : start],
        after=text[end : end + PREVIEW_CONTEXT_CHARS],
        address=address,
        outcome=outcome,
    )

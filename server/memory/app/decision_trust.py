"""The fields every decision row carries on every read: where it came from (`origin`), its
outcome quote with the turn it was said in (`quote`), whether its document is gone while a
person keeps it (`source_gone`), whether a person stands behind it (`confirmation`, folded
from its review records) and the words to check against the recording (`check_flags`). A
read of one decision also serves the review actions the caller may take on it
(`review_actions`, `review_refusals` with their sentences, `caller_participant`,
`caller_review`), what it waits for in the review queue (`review_kinds`) with its pending
proposed revision (`proposed_revision`), and how to use it (`use_guidance`,
`decision_guidance`): an unconfirmed mined decision is a lead, and one whose document is
gone has no source to check. A read that serves the people fields (who decided, who owns
it, when it is due, each with its basis) or the review actions reads the active records of
the page's decisions, one statement per namespace; one that serves the people fields alone
reads nothing else but the heads a row that waits for its shared row is told by.

A page is read in rounds, never per row: the edges of the extractor's rows, the review
records of every decision, the active records, for a quote's link the facts of the
documents they cite, and the heads a row that waits for its shared row is told by, side by
side, such a row keeping the lineage and active record read for it only as those heads
find (`_shared_served`); then, when an edge names the versions it supports, the active
records and proposals that tell which edge speaks (`_versions_round`); then the facts of a
document a speaking edge quotes that no row cites. A document in another namespace than
the decision's serves its facts and links only to a caller who may read that namespace;
its recorded participant emails and person keys decide only whether the caller took part,
and are never served. Nothing here raises: a read that fails leaves its fields at their
defaults and names itself in `degraded` (`decision_trust: …`).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import (
    Awaitable,
    Collection,
    Container,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final, NamedTuple, TypeGuard, cast

from pydantic import BaseModel

from server.auth import aliases as auth_aliases
from server.auth.authz import row_reach
from server.auth.fail_closed import keeping_unverified
from server.core import label_scope, request_work
from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.hashing import served_content_sha256
from server.core.naming import is_mirror_name, is_shadow, target_of
from server.core.principals import HUMAN_PREFIX
from server.knowledge.app import discussion_reads, field_masking
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.api.models_crud import DecisionReviewText, MemoryGetByIdOutput, MemoryGetOutput
from server.memory.api.models_trust import (
    PEOPLE_SERVED,
    CheckFlagOut,
    Confirmation,
    DecisionPeopleFields,
    DecisionTrustOptional,
    DecisionTrustOut,
    Origin,
    ProposedRevisionOut,
    QuoteOut,
    ReviewEntry,
    RevisionChange,
    RevisionField,
    RevisionSource,
)
from server.memory.app import (
    decision_gates,
    decision_mirror,
    decision_owners,
    decision_review_rights,
    person_identity,
)
from server.memory.app.code_link_reads import guidance_code_states
from server.memory.app.decision_people_resolve import served_addresses
from server.memory.app.decisions import parse_record_json
from server.memory.app.event_ref_reads import guidance_event_flags
from server.memory.app.provenance import deciding_actor
from server.memory.app.use_guidance import guidance_source_states
from server.memory.domain import decision_versions, memory_stage, trust
from server.memory.domain.decision_people import People, PeopleAddresses, read_people
from server.memory.domain.decision_schema import OWNER_TAG, PROPOSED_TAG, outcome_open
from server.memory.domain.decision_scope import scope_value
from server.memory.domain.decision_statement import alternatives, memory_value
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.lineage import (
    AUTHOR_STANCES,
    EXTRACTOR_AGENT,
    REMOVAL_CAUSES,
    SUPPORTING_STATES,
    CheckFlag,
    LineageEdge,
    MemoryKey,
    Quote,
    own_edges,
    parse_citation,
    pick_cited,
)
from server.memory.domain.provenance import copied_of, copied_with, fenced_class
from server.memory.domain.quote_turns import (
    flag_quote,
    precision_of,
    quote_link,
    quote_offset_text,
    section_window_text,
)
from server.memory.domain.review_copy import refusal_text
from server.memory.domain.review_state import (
    CALLER_REVIEWS,
    MINED_ORIGINS,
    REWRITE_ACTIONS,
    CallerReview,
    ReviewRecord,
    RowFacts,
    adopted,
    allowed_actions,
    derive_confirmation,
    own_reject,
    own_standing,
    people_lead,
    revision_changes,
    row_kinds,
    unconfirmed_kind,
)
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.use_guidance import DiscussionFacts, UseGuidance, guidance_for_row
from server.memory.store import (
    MemoryRow,
    decision_proposals,
    decision_rederivations,
    decision_reviews,
    decision_sources,
)
from server.memory.store.decision_proposals import Proposal
from server.memory.store.reads import guidance_heads, served_live_heads
from server.memory.store.records import (
    DecisionRecord,
    active_decision_records,
    decision_record_lock,
)
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.base import Role

# The review actions a read with `with_actions` serves.
ACTION_WIRE: Final = frozenset(
    {
        "review_actions",
        "review_refusals",
        "review_refusal_text",
        "caller_participant",
        "caller_review",
        "review_kinds",
        "proposed_revision",
    }
)
# The people fields `trust_fields` reads from the decisions' active records.
PEOPLE_WIRE: Final = frozenset(PEOPLE_SERVED)
# The people fields that read the persons' addresses for the reader as well, only for a
# read whose `want` names one: a read that serves every trust field (`want` None) reads
# none.
ADDRESS_WIRE: Final = frozenset({"decision_maker_address", "owner_address"})
# The people fields every read that serves a decision row serves: its people, without
# their addresses.
ROW_PEOPLE_WIRE: Final = PEOPLE_WIRE - ADDRESS_WIRE
# The wire fields `trust_fields` computes; `want` names those a read serves. The people
# fields among them are read from the decisions' active records.
TRUST_WIRE: Final = (
    frozenset(
        {
            "origin",
            "check_flags",
            "quote",
            "source_gone",
            "rederiving",
            "confirmation",
            "reviews",
            "lineage_folded",
        }
    )
    | ACTION_WIRE
    | ROW_PEOPLE_WIRE
)
# The fields read from a decision's review records: a check flag's `reviewed` is.
REVIEW_WIRE: Final = frozenset({"confirmation", "reviews", "check_flags"}) | ACTION_WIRE
# The trust fields a decision's use guidance is decided with (`facts_of`).
GUIDANCE_WIRE: Final = frozenset({"origin", "confirmation", "check_flags", "source_gone"})
# not a setting: the bound of a single-row read's guidance reads (memory.get, get_by_id)
ROW_GUIDANCE_TIMEOUT_S: Final = 0.05
# The head columns `row_facts` reads: a row served without them is read again for them.
_FACT_COLUMNS: Final = (
    "content_sha256",
    "actor",
    "status",
    "pinned",
    "verified_by",
    "verified_sha256",
    "verified_at",
    "confirmed_at",
)
# Which of a row's own edges speaks for it: live, else kept, else refused, else any other.
_EDGE_RANK: Final = {"live": 0, "kept": 1, "refused": 2}

Row = MemoryRow | Mapping[str, Any]
_IDENTITY: Final = ("namespace", "agent", "user_id", "session_id", "memory_key")
# (namespace, agent, user_id, session_id, memory_key, memory_id): the stored row a row is.
RowAt = tuple[str, str, str, str, str, str]
DocAddress = tuple[str, str]  # (doc_namespace, source_uri)


@dataclass(slots=True)
class TrustFields:
    origin: str  # meeting | chat | email | issue | document | recorded
    check_flags: list[CheckFlagOut] = field(default_factory=list)
    quote: QuoteOut | None = None  # the outcome quote (the edge's first) with its turn
    # The quoted document's title and address, set only where the read of its facts found
    # it and the caller may read it: what a search hit names of where the quote was said.
    source_title: str = ""
    quote_source: DocAddress | None = None
    source_gone: bool = False  # an edge kept with a removal cause: its document is gone
    # One of its versions is stated again from its remaining sources after a privacy
    # removal stripped it (`decision_rederive`): every review action waits, and when that
    # version is the current one it states no text and its quote is a remaining source's.
    rederiving: bool = False
    confirmation: Confirmation = field(default_factory=Confirmation)
    reviews: list[ReviewEntry] | None = None  # only for a read with include_reviews
    review_text: DecisionReviewText | None = None  # only for an edit by id
    review_record_version: str | None = None
    # Only for a read with `with_actions`: the caller's review actions and refusals.
    review_actions: list[str] | None = None
    review_refusals: dict[str, str] | None = None  # action -> reason
    review_refusal_text: dict[str, str] | None = None  # action -> its sentence
    caller_participant: bool | None = None
    caller_review: str | None = None  # the action of the caller's standing review, or ''
    # Only for a read that serves a people field: the active record's people fields, None
    # when the record was not read, and with an address field their addresses for the
    # reader.
    people: People | None = None
    people_addresses: PeopleAddresses | None = None
    # The class the active record `people` was read from stores: '' for a record that
    # stores none, and where no record was read. A row that carries the people names the
    # copied class the record is read by (`apply_trust`).
    people_class: str = ""
    # The decision's sources folded past the lineage cap: its live and kept folded edges.
    lineage_folded: int = 0
    # A read of the people fields alone (`_people_only`): only they are set on a model.
    people_only: bool = False
    # Whether the active record's owner or decision maker is a lead (`people_lead`), where
    # the record was read: for the people fields or the review actions.
    lead: bool = False
    # Only for a read with `with_actions`: the kinds the decision waits for, None when its
    # records went unread, and its pending proposed revision.
    review_kinds: list[str] | None = None
    proposed_revision: ProposedRevisionOut | None = None
    # Where `proposed_revision` was stated: its document's namespace and address.
    revision_source: DocAddress | None = None

    def offer_nothing(self) -> None:
        """No review action, for a read that could not decide which the caller may take."""
        self.review_actions, self.review_refusals, self.review_refusal_text = [], {}, {}
        self.caller_participant, self.caller_review = False, ""


class ReviewOffer(NamedTuple):
    """What a caller may do to one decision."""

    participant: bool  # they took part in its item (`took_part`)
    actions: list[str]
    refusals: dict[str, str]  # action -> reason


class CallerIds(NamedTuple):
    """Whom a participant is matched against: a person's lower-cased spellings (their
    handle, verified emails and verified aliases), which an item's recorded emails are
    compared with, and the person keys of those spellings, which its participants' and
    its speaker's keys are."""

    spellings: tuple[str, ...] = ()
    keys: frozenset[str] = frozenset()


def _item_facts(origin: str, facts: ItemFacts | None) -> ItemFacts | None:
    """The facts of the item a decision of `origin` was mined from; none for a recorded
    decision or an item not read."""
    return facts if origin in MINED_ORIGINS else None


def took_part(caller: str, ids: CallerIds, origin: str, facts: ItemFacts | None) -> bool:
    """Whether `caller`, a person, took part in the item a decision of `origin` was mined
    from (`facts`): one of their spellings is among its recorded emails, or one of their
    person keys among the keys of its participants and its speaker; a name never
    matches."""
    item = _item_facts(origin, facts)
    if item is None or not caller.startswith(HUMAN_PREFIX):
        return False
    return not item.participant_emails.isdisjoint(ids.spellings) or not (
        item.participant_keys.isdisjoint(ids.keys)
    )


def review_offer(
    *,
    caller: str,
    ids: CallerIds,
    can_write: bool,
    is_admin: bool,
    origin: str,
    facts: ItemFacts | None,
    row: RowFacts,
    records: Sequence[ReviewRecord],
    revision: ProposedRevisionOut | None = None,
) -> ReviewOffer:
    """The review actions `caller` (the folded deciding actor) may take on the decision:
    a person who took part in the item it was mined from (`took_part`, on its item's
    `facts`, by `ids`) confirms with read access. `records` are the adopted records;
    `is_admin`: the caller administers the decision's namespace; `revision`: its pending
    proposed revision, which a writer accepts or declines."""
    participant = took_part(caller, ids, origin, facts)
    item = _item_facts(origin, facts)
    actions, refusals = allowed_actions(
        can_write=can_write,
        is_admin=is_admin,
        caller=caller,
        caller_participant=participant,
        item_has_participants=item is not None
        and bool(item.participant_emails or item.participant_keys),
        origin=origin,
        row=row,
        records=records,
        proposed=revision is not None,
        stale=revision is not None and revision.stale,
    )
    return ReviewOffer(participant, actions, refusals)


class ReviewChoice(NamedTuple):
    """The review fields one decision serves one caller."""

    actions: list[str]
    refusals: dict[str, str]  # action -> reason
    refusal_text: dict[str, str]  # action -> its sentence
    participant: bool
    caller_review: CallerReview  # the action of the caller's standing review, or ''


def review_choice(
    *,
    caller: str,
    ids: CallerIds,
    can_write: bool,
    is_admin: bool,
    origin: str,
    facts: ItemFacts | None,
    row: RowFacts,
    records: Sequence[ReviewRecord],
    revision: ProposedRevisionOut | None = None,
    source: str = "",
) -> ReviewChoice:
    """`review_offer`, with the sentence of each refusal naming only the caller's own
    spellings (`ids`), the item's kind and `source`, the name of the source it came from
    ('' unless the caller may read its document: `CitedFacts.source`), and the action of
    the caller's own standing review, the record their withdraw takes back: their mark on
    a rejected decision, else their confirmation, or else their mark still standing on an
    active decision (`decision_review._own_to_withdraw`). A decision stored in its
    namespace's derived shadow (`row.stored_apart`) is offered neither correct nor accept,
    open or refused: decision.review refuses either there 422 `label_too_wide`, as
    memory.update_by_id refuses its revision."""
    offer = review_offer(
        caller=caller,
        ids=ids,
        can_write=can_write,
        is_admin=is_admin,
        origin=origin,
        facts=facts,
        row=row,
        records=records,
        revision=revision,
    )
    actions, refusals = offer.actions, offer.refusals
    if row.stored_apart:
        actions = [a for a in actions if a not in REWRITE_ACTIONS]
        refusals = {a: why for a, why in refusals.items() if a not in REWRITE_ACTIONS}
    mine = (
        own_reject(records, caller)
        if row.status == "rejected"
        else own_standing(records, caller) or own_reject(records, caller)
    )
    action = mine.action if mine is not None else ""
    return ReviewChoice(
        actions,
        refusals,
        {
            a: refusal_text(
                a,
                why,
                origin=origin,
                participant=offer.participant,
                emails=ids.spellings,
                source=source,
            )
            for a, why in refusals.items()
        },
        offer.participant,
        action if action in CALLER_REVIEWS else "",
    )


def served_flags(
    speaking: LineageEdge, stating: LineageEdge | None
) -> list[tuple[LineageEdge, CheckFlag]]:
    """The check flags a mined decision serves, each with the edge that holds it, a
    meeting's alone (a chat's words were typed, a document's were not heard): those on its
    text from the edge that stated the text (`stating`, else `speaking`), since a later
    source that restated the decision flags the same text by its own speakers or none,
    then those on its quote from `speaking`, whose quote is served; each edge's in their
    stored order."""
    text = stating or speaking
    return [
        *((text, f) for f in text.check_flags if f.field != "quote" and text.origin == "meeting"),
        *(
            (speaking, f)
            for f in speaking.check_flags
            if f.field == "quote" and speaking.origin == "meeting"
        ),
    ]


def check_flags_out(
    speaking: LineageEdge,
    stating: LineageEdge | None,
    confirmation: Confirmation,
    *,
    files: Mapping[DocAddress, int],
) -> list[CheckFlagOut]:
    """The served check flags of a mined decision (`served_flags`): each with the
    recording file of the quote of its own edge its time comes from (`flag_quote`) and
    where to listen in it, read against the `files` recording files of the edge's document
    (0 when not known), and checked once a person confirmed or edited the decision at its
    current content."""
    checked = confirmation.state in ("confirmed", "corrected")
    out = []
    for edge, f in served_flags(speaking, stating):
        q = flag_quote(f, edge.quotes)
        file = q.recording_file if q is not None else 0
        precision = precision_of("meeting", q) if q is not None else "section"
        count = files.get(edge.address, 0)
        out.append(
            CheckFlagOut(
                **asdict(f),
                reviewed=checked,
                recording_file=file,
                offset_text=quote_offset_text(f.offset_ms, precision, file=file, files=count),
            )
        )
    return out


def recording_files(
    facts: Mapping[DocAddress, ItemFacts], readable: Collection[str]
) -> dict[DocAddress, int]:
    """The recording file count of each document of `facts` the caller may read, by its
    address: a flag's offset names the count to a reader of its document alone."""
    return {a: f.recording_files for a, f in facts.items() if a[0] in readable}


def cited_facts(
    edge: LineageEdge | None,
    cite: tuple[str, list[str]] | None,
    facts: Mapping[DocAddress, ItemFacts],
) -> ItemFacts | None:
    """The facts of the document a mined decision is judged on: the one its edge quotes,
    with the edge's speaker among its participants' keys, else the one its citation names
    among those read."""
    if edge is not None and edge.address in facts:
        quoted = facts[edge.address]
        if not edge.speaker_keys:
            return quoted
        return replace(quoted, participant_keys=quoted.participant_keys | set(edge.speaker_keys))
    if cite is None:
        return None
    ns, candidates = cite
    return facts.get((ns, pick_cited(candidates, [uri for n, uri in facts if n == ns])))


def _judged_namespace(edge: LineageEdge | None, cite: tuple[str, list[str]] | None) -> str:
    """The namespace of the document a review judges the caller's part on: the one the
    speaking edge quotes, else the cited one; '' for neither."""
    if edge is not None:
        return edge.doc_namespace
    return cite[0] if cite else ""


class CitedFacts(NamedTuple):
    """The facts of the document a mined decision cites, and whether the caller may read
    it. Its recorded participant emails and person keys decide whether the caller took
    part either way; nothing else of a document the caller may not read is served."""

    cited: ItemFacts | None
    readable: bool

    @property
    def shown(self) -> ItemFacts | None:
        """The facts a read shows: none of a document the caller may not read."""
        return self.cited if self.readable else None

    @property
    def source(self) -> str:
        """The name of the source the document came from, as a refusal's sentence names
        it; '' for a document the caller may not read."""
        return self.shown.source_name if self.shown is not None else ""


def cited_doc(
    edge: LineageEdge | None,
    cite: tuple[str, list[str]] | None,
    docs: CitedDocs,
    readable: Container[str],
) -> CitedFacts:
    """`cited_facts` among `docs`, readable when the namespaces of the decision's edge
    and of its citation, those it has, are all among `readable`."""
    spaces = {cite[0]} if cite is not None else set()
    if edge is not None:
        spaces.add(edge.doc_namespace)
    shown = bool(spaces) and all(ns in readable for ns in spaces)
    return CitedFacts(cited_facts(edge, cite, docs.facts), shown)


def wanted_trust_fields(fields: Iterable[str] | None) -> frozenset[str] | None:
    """The trust fields a `fields` whitelist serves; None (all) without one."""
    return TRUST_WIRE & frozenset(fields) if fields else None


def declared_trust_fields(*models: type[BaseModel]) -> frozenset[str]:
    """The trust fields the model classes declare, people fields included: all a read
    serving them computes."""
    return (TRUST_WIRE | PEOPLE_WIRE).intersection(name for m in models for name in m.model_fields)


def apply_trust(model: BaseModel, t: TrustFields | DecisionTrustOut | None) -> None:
    """Set each trust field `model` declares from `t`, a row's computed fields or a decision
    row that carries them, and the people fields when `t` read or carries them; nothing
    when `t` is None. A model that takes its people from an active record names the class
    that record is read by (`_name_people_class`)."""
    if t is None:
        return
    if not isinstance(t, TrustFields) or not t.people_only:
        for name in declared_trust_fields(type(model)) - PEOPLE_WIRE:
            if hasattr(t, name):
                setattr(model, name, getattr(t, name))
    people: People | DecisionPeopleFields | None
    addresses: PeopleAddresses | None
    if isinstance(t, TrustFields):
        people, addresses = t.people, t.people_addresses
    else:
        people, addresses = t, None
    if people is not None and isinstance(model, (DecisionPeopleFields, DecisionTrustOptional)):
        model.set_people(people, addresses)
        if isinstance(t, TrustFields):
            _name_people_class(model, t.people_class)


def class_with_people(named: str, record_class: str) -> str:
    """The class a memory row that names `named` names once it carries the people of its
    decision's active record, which stores `record_class`: the copied class of the two
    (`provenance.copied_with`), as a decision read names it (`decision.read_class`), and
    `named` where that is none or the record stores no class, which is read by its row's."""
    return (copied_with(record_class, named) if record_class else "") or named


def _name_people_class(model: BaseModel, record_class: str) -> None:
    """Name on `model`, a memory row of any type whose people were read from its decision's
    active record, one that names no one included, the class that record is read by, as
    a decision read names it (`decision.read_class`): the copied class of `record_class`,
    the class the record stores, and of the class the row names, where there is one
    (`class_with_people`). The fence then reads the people as text copied from outside
    Loom, with the row's text beside them. A record that stores no class is read by its
    row's, which the model names already, and a model that names no class is left as it
    is: the fence reads a pack guidance entry's people on any class
    (`prompt_fence.UNTRUSTED_ANY_CLASS_FIELDS_UNDER`). A conflict row names its memory's
    copied class and takes its record's here, and the fence reads its people beside any
    basis and with none (`prompt_fence.UNCLASSED_PEOPLE_UNDER` says why). A model that
    names the class its row stores, '' for a row that stores none
    (`DecisionTrustOptional.names_stored_class`), has the record's class joined to the
    one that row is read by (`fenced_class`), by which the fence reads the row with no
    record too (`prompt_fence.STORED_CLASS_UNDER`)."""
    named = getattr(model, "source_class", None)
    if not record_class or not isinstance(named, str):
        return
    stored = getattr(type(model), "names_stored_class", False)
    read_by = class_with_people(fenced_class(named) if stored else named, record_class)
    if read_by != named:
        setattr(model, "source_class", read_by)  # noqa: B010 — the field is the model's, not BaseModel's


def quote_out(
    origin: str, section: str, q: Quote, f: ItemFacts | None, *, doc_readable: bool = True
) -> QuoteOut:
    """The served form of a stored quote. `f`, the cited document's facts, gives the link
    and the recording file count; a document the caller may not read (`doc_readable`
    False) serves the decision's own copy of the words alone, no link."""
    facts = f if doc_readable else None
    files = facts.recording_files if facts else 0
    precision = precision_of(origin, q)
    meeting = origin == "meeting"
    permalink = q.permalink if doc_readable else ""
    link, link_kind = quote_link(
        origin,
        permalink=permalink,
        recording_link=facts.recording_link if facts else "",
        source_link=facts.source_link if facts else "",
    )
    # A section heading over a later recording file reads on the first file's timeline,
    # so a window is served only when the facts name one file.
    one_file = facts is not None and facts.recording_files <= 1
    return QuoteOut(
        text=q.text,
        turn_id=q.turn_id,
        speaker=q.speaker,
        offset_start_ms=q.offset_start_ms,
        offset_end_ms=q.offset_end_ms,
        said_at=q.said_at,
        permalink=permalink,
        recording_file=q.recording_file,
        recording_files=files,
        offset_text=(
            quote_offset_text(q.offset_start_ms, precision, file=q.recording_file, files=files)
            if meeting
            else ""
        ),
        link=link,
        link_kind=link_kind,
        time_precision=precision,
        section_window=(
            section_window_text(section) if meeting and q.turn_id is None and one_file else ""
        ),
    )


def _field(row: Row, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def _key(row: Row) -> MemoryKey:
    agent, user_id, session_id = (str(_field(row, n)) for n in ("agent", "user_id", "session_id"))
    return (
        str(_field(row, "namespace")),
        agent,
        user_id,
        session_id,
        str(_field(row, "memory_key")),
    )


def _stored_key(row: Row) -> MemoryKey:
    """The key a decision's edges, active record, re-derivations and proposals are stored
    under: its namespace's, whichever name holds its row, since a labelled write moves the
    row into the derived shadow and back and the extractor writes under the namespace alone
    (`decision_proposals.stored_key`). A live row under each name shares them, save one that
    waits for its shared row (`_waits_for_shared`), which takes them only as
    `_shared_served` finds: a kept version beside a shared row of another id, or beside one
    the request may not read, takes none of them."""
    return decision_proposals.stored_key(_key(row))


def _kept(row: Row) -> bool:
    """Whether `row` is a person's kept version, which keeps the decision's id beside the
    shared version and is its person's own (`label_scope.holds_kept`): decision.review
    acts on the shared version alone, so a kept one waits for no review and offers none."""
    return label_scope.holds_kept(_field(row, "input_namespaces") or ())


def _waits_for_shared(row: Row) -> bool:
    """Whether `row` keeps the lineage and active record read for it only once
    `_shared_served` finds it may: one stored in the derived shadow that is a person's kept
    version (`_kept`), or that carries no label entries to tell (`input_namespaces`), as a
    listing's row does."""
    if not is_shadow(str(_field(row, "namespace"))):
        return False
    return _field(row, "input_namespaces") is None or _kept(row)


class _Lineage(NamedTuple):
    """What the reads of the mined decisions' lineage found: the rows that keep their
    lineage (every mined row but a waiting one `_shared_served` does not take), the edges
    of the keys those rows hold, the documents the mined rows cite and the ids of those kept
    rows re-derived (None: unread)."""

    rows: dict[str, Row]
    edges: dict[MemoryKey, list[LineageEdge]]
    docs: CitedDocs
    rederiving: frozenset[str] | None


async def _shared_served(
    org: str, waiting: Mapping[str, Row], *, timeout_s: float | None
) -> dict[str, Row]:
    """Those of `waiting` (memory id -> a row that `_waits_for_shared`) that take what is
    stored under the namespace's key (`_stored_key`): a mined row's lineage, and the active
    record a row's lead and people come from (`_records_round`). A person's kept version
    takes them only while the request is served the shared row beside it, the live head of
    its id at its identity in the namespace: they are the shared row's, the record is its
    writer's at the key whatever id holds it, and a later revision of that row adds its
    evidence's removals, which a kept version, never revised by it, does not carry. So a
    kept version beside a shared row of another id, or one the request may not read, takes
    none of them, as one beside no shared row, and no read after it depends on that row's
    edges (`_lineage_round`) or record. A row that carries no label entries is told by its
    own head: a labelled shared version, not kept, takes them as its own. At most one head
    read per trust call, made when it reads the lineage or record of such a row
    (`reads.served_live_heads`). A read that fails, or runs past `timeout_s`, takes none of
    them and names `decision_trust: shared_rows_unread` in `degraded`."""
    if not waiting:
        return {}
    shared = {mid: (org, *_stored_key(r)) for mid, r in waiting.items()}
    untold = {
        mid: (org, *_key(r)) for mid, r in waiting.items() if _field(r, "input_namespaces") is None
    }
    try:
        heads = await _bounded(
            served_live_heads(sorted({*shared.values(), *untold.values()})), timeout_s
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "shared_rows_unread", e)
        heads = {}

    def takes(mid: str) -> bool:
        if mid in untold:
            own = heads.get(untold[mid])
            if own is None or own.memory_id != mid:
                return False
            if not label_scope.holds_kept(own.entries):
                return True
        head = heads.get(shared[mid])
        return head is not None and head.memory_id == mid

    return {mid: r for mid, r in waiting.items() if takes(mid)}


def _shared_read(
    org: str, rows: Iterable[Row], timeout_s: float | None
) -> asyncio.Future[dict[str, Row]]:
    """The one head read of a trust call (`_shared_served`), over those of `rows` that
    `_waits_for_shared`, started now so the lineage and records rounds each await it
    beside their own reads."""
    waiting = {str(_field(r, "memory_id")): r for r in rows if _waits_for_shared(r)}
    return asyncio.ensure_future(_shared_served(org, waiting, timeout_s=timeout_s))


async def _lineage_round(
    org: str,
    mined: Mapping[str, Row],
    cited: Mapping[str, set[str]],
    page: set[str],
    *,
    served: Awaitable[Mapping[str, Row]],
    with_facts: bool,
    for_emails: bool,
    rederiving: bool,
    timeout_s: float | None,
) -> _Lineage:
    """The lineage of the `mined` decisions (memory id -> row): their edges and the
    documents `cited` names (`_read_round`) and, with `rederiving`, which of them are being
    stated again (`rederiving_of`), each within `timeout_s`, read beside the head read
    `served` awaits, which decides which rows that wait for their shared row keep theirs
    (`_shared_served`). A waiting row that read does not take drops its row, its key's
    edges unless another row holds that key, and its re-derivation, so no read after this
    one depends on its shared row's edges. Its edges and re-derivations are read whatever
    the head read finds: this round sends the same statements whether its shared row is
    served, hidden or absent."""
    waiting = {m: r for m, r in mined.items() if _waits_for_shared(r)}
    (edges, docs), stated, served_rows = await asyncio.gather(
        _read_round(
            org,
            mined,
            cited,
            page,
            with_facts=with_facts,
            for_emails=for_emails,
            timeout_s=timeout_s,
        ),
        rederiving_of(org, mined.values(), timeout_s=timeout_s)
        if rederiving
        else skipped(frozenset[str]()),
        served,
    )
    dropped = waiting.keys() - served_rows.keys()
    rows = {m: r for m, r in mined.items() if m not in dropped}
    held = {_stored_key(r) for r in rows.values()}
    return _Lineage(
        rows,
        {k: e for k, e in edges.items() if k in held},
        docs,
        None if stated is None else stated - dropped,
    )


def _mined_key(key: MemoryKey) -> bool:
    """Whether `key` is under the extractor's identity."""
    return key[1:4] == (EXTRACTOR_AGENT, "-", "-")


def is_mined(row: Row) -> bool:
    """Whether `row` is the extractor's: a decision mined from a document."""
    return _mined_key(_key(row))


def _names_proposal(edge: LineageEdge, proposals: Collection[str]) -> bool:
    """Whether `edge` names a proposal of its decision as its version, which a placement
    writes alone: it supports a change waiting for a reviewer, so it is no source of the
    decision (`decision_filters.edge_rows_sql` leaves it out of an origin alike)."""
    return len(edge.record_ids) == 1 and edge.record_ids[0] in proposals


def _speaking_edge(edges: Iterable[LineageEdge], active_id: str) -> LineageEdge | None:
    """The edge among `edges`, sources of one decision, that speaks for it: one that
    supports its active record `active_id` ('' when unread: an edge that names no version)
    before one of another version, so its quote states the text the decision serves; then
    by state (`_EDGE_RANK`): a source still read, whose quote a reader can open, before one
    a person kept after its document left every read, which would serve the decision as
    gone; then one that holds a quote before one that holds none (a folded edge, or one
    whose quotes an erasure emptied); then the newest said (`said_order`), so its quote is
    the latest the decision's sources hold. None without one."""
    return min(
        edges,
        key=lambda e: (
            not decision_versions.supports(e, active_id, active_id=active_id),
            _EDGE_RANK.get(e.state, len(_EDGE_RANK)),
            not e.quotes,
            *(-at.timestamp() for at in decision_versions.said_order(e)),
        ),
        default=None,
    )


def own_edge(
    memory_id: str | None,
    edges: Iterable[LineageEdge],
    *,
    active_id: str,
    proposals: Collection[str],
    stated: bool = False,
) -> LineageEdge | None:
    """The row's own edge (`memory_id` its own; any of the key's for None, a row not
    read) that speaks for it (`_speaking_edge`, by the row's active record `active_id`),
    never one that names one of the key's `proposals`; with `stated` the one among those
    that stated a version (`AUTHOR_STANCES`), whose flags mark the text the row serves.
    None without one."""
    return _speaking_edge(
        (
            e
            for e in edges
            if memory_id in (None, e.memory_id)
            and not _names_proposal(e, proposals)
            and (not stated or e.stance in AUTHOR_STANCES)
        ),
        active_id,
    )


class Versions(NamedTuple):
    """What tells which of a decision's edges speaks for it (`own_edge`), by key."""

    active: Mapping[MemoryKey, str]  # its active record's id
    proposals: Mapping[MemoryKey, frozenset[str]]  # the ids of its stored proposals

    def edge(
        self,
        memory_id: str | None,
        key: MemoryKey,
        edges: Iterable[LineageEdge],
        *,
        stated: bool = False,
    ) -> LineageEdge | None:
        """`own_edge` of the row `memory_id` of `key` among `edges`."""
        return own_edge(
            memory_id,
            edges,
            active_id=self.active.get(key, ""),
            proposals=self.proposals.get(key, frozenset()),
            stated=stated,
        )


def names_versions(edges: Iterable[LineageEdge]) -> bool:
    """Whether any of `edges` names the versions it supports; one that names none supports
    the active one and no proposal, so its decision's versions need no read."""
    return any(e.record_ids for e in edges)


async def edge_versions(
    org: str, edges: Mapping[MemoryKey, Sequence[LineageEdge]], active: Mapping[MemoryKey, str]
) -> Versions:
    """The `Versions` of the keys of `edges` whose edges name versions (`names_versions`):
    their proposals' ids, and their active records' where `active` (key -> active record
    id, read by the caller) does not hold them, read side by side. Raises when a read
    fails."""
    named = [k for k, es in edges.items() if names_versions(es)]
    if not named:
        return Versions(active, {})
    found, proposals = await asyncio.gather(
        _active_ids(org, [k for k in named if k not in active]), _proposal_ids(org, named)
    )
    return Versions({**active, **found}, proposals)


def _by_namespace(keys: Iterable[MemoryKey]) -> dict[str, list[str]]:
    by_ns: dict[str, set[str]] = {}
    for key in keys:
        by_ns.setdefault(key[0], set()).add(key[4])
    return {ns: sorted(names) for ns, names in by_ns.items()}


async def _active_ids(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, str]:
    """key -> the id of its writer's active decision record, one read per namespace."""
    if not keys:
        return {}
    by_ns = _by_namespace(keys)
    found = await asyncio.gather(
        *(active_decision_records(org, ns, names) for ns, names in by_ns.items())
    )
    return {
        (ns, *rec.identity, rec.memory_key): rec.record_id
        for ns, records in zip(by_ns, found, strict=True)
        for rec in records
    }


async def _proposal_ids(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, frozenset[str]]:
    """key -> the ids of its stored proposals, in any state, one read per namespace, each
    read under the key it is stored under (`decision_proposals.stored_key`)."""
    stored = {key: decision_proposals.stored_key(key) for key in keys}
    by_ns = _by_namespace(stored.values())
    found = await asyncio.gather(
        *(decision_proposals.ids_of(org, ns, names) for ns, names in by_ns.items())
    )
    ids = {k: held for of_ns in found for k, held in of_ns.items()}
    return {key: ids[at] for key, at in stored.items() if at in ids}


async def _bounded[T](read: Awaitable[T], timeout_s: float | None) -> T:
    return await (read if timeout_s is None else asyncio.wait_for(read, timeout_s))


async def _reads(org: str, ns: str) -> bool:
    with keeping_unverified():
        reach = await row_reach(org, ns, Role.VIEWER)
    if reach is None:
        degradations.partial("identity", "decision_source_unverified")
    return bool(reach)


class CitedDocs(NamedTuple):
    """The cited document namespaces the caller may read, the facts read keyed by document
    address, and the namespaces whose facts could not be read."""

    readable: set[str]
    facts: dict[DocAddress, ItemFacts]
    unread: set[str]


async def _document(
    org: str,
    ns: str,
    uris: set[str],
    *,
    own: bool,
    with_facts: bool,
    for_emails: bool,
    unread_reason: str,
) -> tuple[bool, dict[str, ItemFacts] | None]:
    """Whether the caller may read the cited document namespace, and with `with_facts`
    the facts of its cited documents when it may, or with `for_emails` whether it may or
    not (their participants decide only whether the caller took part); None when
    they could not be read, named in `degraded` as `decision_trust: <unread_reason>`. The
    facts of a namespace the caller may read are those a read of the documents serves
    (`_masked_facts`), and field classes that cannot be read leave them unread. The
    facts add to an answer the caller gets either way, so a grant that cannot be read
    answers no and is named in `degraded` (`identity: decision_source_unverified`), since
    the answer may then be short."""
    readable = own or await _reads(org, ns)
    if not (with_facts and (readable or for_emails)):
        return readable, {}
    try:
        facts = await discussion_reads.item_facts(org, ns, sorted(uris))
        return readable, await _masked_facts(org, ns, facts) if readable else facts
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", unread_reason, e)
        return readable, None


async def _masked_facts(org: str, ns: str, facts: Mapping[str, ItemFacts]) -> dict[str, ItemFacts]:
    """`facts` with each document's title and topic masked under it, as a search serves
    them (`field_masking.mask_texts`, surface `search`): the values of a field class the
    request does not read in `ns` read `masked`. The participants, matched and never
    served, stay as read."""
    held = list(facts.items())
    texts = await field_masking.mask_texts(
        org, [((ns, f.source_uri), (f.title, f.topic)) for _, f in held], "search"
    )
    return {
        uri: replace(f, title=title, topic=topic)
        for (uri, f), (title, topic) in zip(held, texts, strict=True)
    }


async def cited_documents(
    org: str,
    cited: Mapping[str, set[str]],
    page: set[str],
    *,
    with_facts: bool,
    for_emails: bool,
    unread_reason: str = "item_facts_unread",
) -> CitedDocs:
    """The cited namespaces' `CitedDocs`, a failed facts read named in `degraded` as
    `decision_trust: <unread_reason>`. A namespace of a row on the page is readable: the
    read served the caller that row."""
    found = await asyncio.gather(
        *(
            _document(
                org,
                ns,
                uris,
                own=ns in page,
                with_facts=with_facts,
                for_emails=for_emails,
                unread_reason=unread_reason,
            )
            for ns, uris in cited.items()
        )
    )
    docs = CitedDocs(set(), {}, set())
    for ns, (readable, facts) in zip(cited, found, strict=True):
        if readable:
            docs.readable.add(ns)
        if facts is None:
            docs.unread.add(ns)
        else:
            docs.facts.update({(ns, uri): f for uri, f in facts.items()})
    return docs


async def speaking_documents(
    org: str,
    edges: Iterable[LineageEdge],
    asked: Mapping[str, set[str]],
    docs: CitedDocs,
    page: set[str],
    *,
    for_emails: bool = False,
    timeout_s: float | None = None,
) -> CitedDocs:
    """`docs`, read for the documents `asked` names (namespace -> source uris), with the
    facts of each of `edges`' documents it did not ask for: a decision's speaking edge is
    its newest said, which may quote a later document than the one its row cites. The
    added read is made only when one is missing, outside a namespace whose read failed,
    and serves facts the caller may read alone, or with `for_emails` the participant
    emails of a document the caller may not read too, for a read that offers the review
    actions, which judge the caller's part on that document. One that fails, or has no
    time left (`timeout_s` at or below 0), leaves them out and their namespaces unread,
    named in `degraded` as `decision_trust: quoted_facts_unread`, or with `for_emails` as
    `decision_trust: item_facts_unread`, which says the actions could not be decided."""
    missing: dict[str, set[str]] = {}
    for e in edges:
        ns, uri = e.address
        if ns not in docs.unread and uri not in asked.get(ns, ()):
            missing.setdefault(ns, set()).add(uri)
    if not missing:
        return docs
    reason = "item_facts_unread" if for_emails else "quoted_facts_unread"
    unread = CitedDocs(docs.readable, docs.facts, docs.unread | set(missing))
    if timeout_s is not None and timeout_s <= 0:
        degradations.partial("decision_trust", reason, "TimeoutError")
        return unread
    try:
        more = await _bounded(
            cited_documents(
                org,
                missing,
                page | docs.readable,
                with_facts=True,
                for_emails=for_emails,
                unread_reason=reason,
            ),
            timeout_s,
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", reason, e)
        return unread
    # A namespace the first read found the caller does not read stays so for this answer:
    # with `for_emails` its facts were read as stored, for their participants alone.
    refused = set(asked) - docs.readable
    return CitedDocs(
        docs.readable | (more.readable - refused),
        docs.facts | more.facts,
        docs.unread | more.unread,
    )


def _cited_uris(cites: Iterable[tuple[str, list[str]] | None]) -> dict[str, set[str]]:
    """namespace -> every document the citations `cites` may name."""
    cited: dict[str, set[str]] = {}
    for cite in cites:
        if cite is not None:
            cited.setdefault(cite[0], set()).update(cite[1])
    return cited


async def fallback_origins(
    org: str, cites: Mapping[str, tuple[str, list[str]] | None]
) -> dict[str, str]:
    """memory_id -> origin of each extractor row with no edge, from the head of the
    document its citation names (the read the edge backfill makes); `document` when the
    citation names none."""
    by_ns: dict[str, set[str]] = {}
    for cite in cites.values():
        if cite is not None:
            by_ns.setdefault(cite[0], set()).update(cite[1])
    namespaces = sorted(by_ns)
    if not namespaces:
        return dict.fromkeys(cites, "document")
    try:
        widened = await decision_gates.versions_ready()
        answers = await asyncio.gather(
            *(
                discussion_reads.document_origins(org, ns, sorted(by_ns[ns]), widened=widened)
                for ns in namespaces
            )
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "origins_unread", e)
        answers = [{} for _ in namespaces]
    heads = dict(zip(namespaces, answers, strict=True))
    out: dict[str, str] = {}
    for mid, cite in cites.items():
        known = heads.get(cite[0], {}) if cite else {}
        head = known.get(pick_cited(cite[1], known.keys())) if cite else None
        out[mid] = head[0] if head else "document"
    return out


def row_facts(row: Row, *, current_sha256: str | None = None) -> RowFacts:
    """A decision head as the review folds read it, from a MemoryRow or a head dict.
    `current_sha256` names the live hash when the caller computed it."""
    sha = current_sha256
    if sha is None:
        sha = (
            trust.selected_row_sha256(row)
            if isinstance(row, Mapping)
            else trust.row_content_sha256(row)
        )
    verified_at = _field(row, "verified_at")
    updated_at = _field(row, "updated_at")
    return RowFacts(
        memory_id=str(_field(row, "memory_id")),
        memory_type=str(_field(row, "memory_type") or ""),
        status=str(_field(row, "status") or "active"),
        pinned=bool(_field(row, "pinned")),
        head_actor=trust.fold_principal(str(_field(row, "actor") or "")),
        current_sha256=sha,
        extractor_row=is_mined(row),
        verified_by=str(_field(row, "verified_by") or ""),
        verified_sha256=str(_field(row, "verified_sha256") or ""),
        verified_at=as_aware_utc(verified_at) if verified_at is not None else None,
        verified_via=str(_field(row, "verified_via") or ""),
        updated_at=as_aware_utc(updated_at) if updated_at is not None else None,
        rejection_reason=str(_field(row, "rejection_reason") or ""),
        stored_apart=is_shadow(str(_field(row, "namespace") or "")),
    )


def _lacks_facts(row: Row) -> TypeGuard[Mapping[str, Any]]:
    """A served dict without the head columns `row_facts` reads: its head is read too."""
    return isinstance(row, Mapping) and not all(c in row for c in _FACT_COLUMNS)


class _Reviews(NamedTuple):
    """What the review read found: memory_id -> the row its facts are read from, the
    records (None when unread), the namespaces the caller may write, and for a read with
    actions those they administer, the caller (the folded deciding actor) and their
    lower-cased spellings."""

    facts: dict[str, RowFacts]
    records: decision_reviews.RecordsRead | None
    writable: frozenset[str]
    administered: frozenset[str] = frozenset()
    caller: str = ""
    ids: CallerIds = CallerIds()
    roles_read: bool = True  # the write roles and spellings were read
    # The per-item decisions no person the list of their item admits may review.
    unreviewed: frozenset[str] = frozenset()


async def caller_ids(org: str, actor: str) -> CallerIds:
    """A person's spellings and person keys, as a participant is matched, from one read of
    the directory's verified tie (`person_identity.identify_tie`), past a link or release
    another process just made; none for any other actor. Read once per request, since a
    worklist read's per-item listers ask for the same person. Raises when the directory
    cannot be read: the handle alone would refuse a participant. An entity key that
    cannot load keys none and notes `decision_people: person_unread`, so the caller is
    matched by their spellings alone, and the next read asks again."""
    if not actor.startswith(HUMAN_PREFIX):
        return CallerIds()
    memo: dict[tuple[str, str], CallerIds] = request_work.memo("decision_trust.caller_ids")
    if (org, actor) in memo:
        return memo[(org, actor)]
    tied, known = await auth_aliases.verified_tie(org, trust.subject_of(actor))
    spellings = tuple(auth_aliases.lowered(tied))
    try:
        identity = await person_identity.identify_tie(org, tied, known=known)
    except Exception as e:  # noqa: BLE001 — an unloaded entity key leaves the spellings
        degradations.partial("decision_people", "person_unread", e)
        return CallerIds(spellings)
    ids = memo[(org, actor)] = CallerIds(spellings, frozenset(identity.keys))
    return ids


async def trust_fields(
    org: str,
    rows: Sequence[Row],
    *,
    with_links: bool = False,
    with_reviews: bool = False,
    with_actions: bool = False,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
    active: Mapping[MemoryKey, str] | None = None,
    review_item: str | None = None,
) -> dict[str, TrustFields]:
    """memory_id -> the trust fields of each decision among `rows` (MemoryRows, or head
    dicts with the identity tuple, `memory_id`, `memory_type` and `source_resource_id`;
    a dict without the head columns `row_facts` reads has its head read for them); other
    rows are absent. `rows` hold one stored row of each id: rows that can hold several,
    under two names or of two writers, are read through `trust_by_row`. `want` names the
    wire fields served (None: all, the people fields among them, which are read from the
    decisions' records, their persons' addresses only when named), and a read no wanted
    field needs is skipped: one that wants the people fields alone reads no edge
    (`_people_only`). A row that waits for its shared row takes the lineage and record
    stored under the namespace's key only as one head read finds (`_shared_served`),
    which the lineage and records rounds share. `with_links` also
    reads the facts of the documents cited and quoted for a meeting quote's link and
    recording file count;
    `with_reviews` serves the review records themselves, with a correction's texts;
    `with_actions` serves the review actions the caller may take, reading the facts of
    the documents the speaking edges quote, else of the cited ones (a namespace the caller
    cannot read only for its participants), the caller's spellings and keys and their write
    role, and the kinds each decision waits for with its pending proposed revision. A
    mined decision whose edges name the versions they support speaks by its active record
    and never by a proposal's edge (`own_edge`): those are read once its edges are
    (`edge_versions`), the active records the people read found or `active` (key -> active
    record id, read by the caller) holds excepted. `timeout_s` bounds the reads together:
    past it a read counts as failed, and an extractor row with no edge read is left out,
    its people fields with it, since the fallback read is not made. A per-item decision,
    read in a mirror, is reviewed by a writer of its collection and by a person who took
    part in the item it governs from, and offers no action when no person its item's list
    admits may review it (`decision_review_rights.reviewers`). Never raises."""
    decisions = [r for r in rows if _field(r, "memory_type") == "decision"]
    wanted = TRUST_WIRE if want is None else (TRUST_WIRE | PEOPLE_WIRE) & want
    if not decisions or not wanted:
        return {}
    with_addresses = bool(wanted & ADDRESS_WIRE)
    if wanted <= PEOPLE_WIRE:
        return await _people_only(
            org, decisions, with_addresses=with_addresses, timeout_s=timeout_s
        )
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    actions = with_actions and bool(wanted & ACTION_WIRE)
    mined = {str(_field(r, "memory_id")): r for r in decisions if is_mined(r)}
    cites = {
        mid: parse_citation(str(_field(r, "source_resource_id") or "")) for mid, r in mined.items()
    }
    page = {str(_field(r, "namespace")) for r in decisions}
    reviewed = bool(wanted & REVIEW_WIRE)
    with_facts = with_links or actions
    cited = _cited_uris(cites.values()) if actions or "quote" in wanted else {}
    people_wanted = bool(wanted & PEOPLE_WIRE)
    reads_records = people_wanted or actions
    served = _shared_read(org, decisions if reads_records else mined.values(), timeout_s)

    # A page of recorded decisions reads their review records alone.
    (lineage, edges, docs, rederiving), reviews, records, proposals = await asyncio.gather(
        _lineage_round(
            org,
            mined,
            cited,
            page,
            served=served,
            with_facts=with_facts,
            for_emails=actions,
            rederiving="rederiving" in wanted or actions,
            timeout_s=timeout_s,
        )
        if mined
        else skipped(_Lineage({}, {}, CitedDocs(set(), {}, set()), frozenset())),
        _review_round(
            org, decisions, with_reviews=with_reviews, actions=actions, timeout_s=timeout_s
        )
        if reviewed
        else skipped(None),
        _records_round(
            org,
            decisions,
            with_addresses=with_addresses,
            timeout_s=timeout_s,
            editing=review_item is not None,
            served=served,
        )
        if reads_records
        else skipped(_Records({}, {}, {})),
        _proposal_round(org, decisions, timeout_s=timeout_s) if actions else skipped({}),
    )
    edges, versions = await _versions_round(
        org, edges, {**records.active, **(active or {})}, _left(deadline)
    )
    own = {
        mid: versions.edge(mid, _stored_key(r), edges.get(_stored_key(r), []))
        if mid in lineage
        else None
        for mid, r in mined.items()
    }
    # A row whose citation was not read is left out rather than read as a document.
    edgeless = {
        mid: cites[mid]
        for mid, e in own.items()
        if e is None and _field(mined[mid], "source_resource_id") is not None
    }
    # A quote links the document its edge quotes, which the citations may not name, and
    # the review actions judge the caller's part on that document's participants, as the
    # edge's origin is judged (`row_docs`), as decision.review judges it.
    quoting = with_facts and "quote" in wanted
    speaking = [e for e in own.values() if e is not None and (actions or (quoting and e.quotes))]
    fallback, quoted = await asyncio.gather(
        fallback_origins(org, edgeless) if edgeless and deadline is None else skipped({}),
        speaking_documents(
            org, speaking, cited, docs, page, for_emails=actions, timeout_s=_left(deadline)
        ),
    )
    readable = quoted.readable | page
    out: dict[str, TrustFields] = {}
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        edge = own.get(mid)
        if mid not in mined:
            out[mid] = TrustFields(origin="recorded")
        elif edge is not None:
            out[mid] = _edge_fields(edge, quoted.facts, readable)
            # The current row's sources, as the placement folds them.
            out[mid].lineage_folded = folded_count(
                own_edges(mid, edges.get(_stored_key(mined[mid]), []))
            )
        elif mid in fallback:
            out[mid] = TrustFields(origin=fallback[mid])
        if mid in out:
            out[mid].rederiving = rederiving is not None and mid in rederiving
        held = records.held.get(mid)
        if mid in out and held is not None:
            out[mid].lead = people_lead(held.people)
            if people_wanted:
                out[mid].people, out[mid].people_addresses = records.people[mid]
                out[mid].people_class = held.source_class
    # Each mined decision's facts of the document its speaking edge quotes, else of the one
    # it cites, for whether the caller took part; absent where they could not be read.
    row_docs = (
        {
            mid: cited_doc(own.get(mid), cite, quoted, readable)
            for mid, cite in cites.items()
            if _judged_namespace(own.get(mid), cite) not in quoted.unread
        }
        if actions
        else None
    )
    if actions:
        await _set_revisions(org, out, decisions, proposals, records.held, edges, page)
    if reviews is not None:
        await _set_reviews(
            org,
            out,
            decisions,
            reviews,
            records,
            with_reviews=with_reviews,
            row_docs=row_docs,
            rederiving=rederiving,
            with_kinds=actions,
            review_item=review_item,
            timeout_s=_left(deadline),
        )
    if "check_flags" in wanted:
        _set_check_flags(out, own, mined, edges, versions, recording_files(quoted.facts, readable))
    return out


async def _set_reviews(
    org: str,
    out: dict[str, TrustFields],
    decisions: Sequence[Row],
    reviews: _Reviews,
    records: _Records,
    *,
    with_reviews: bool,
    row_docs: Mapping[str, CitedFacts] | None,
    rederiving: Collection[str] | None,
    with_kinds: bool,
    review_item: str | None,
    timeout_s: float | None,
) -> None:
    """The review fields of `out` from `reviews`: which decisions the caller reviews
    (`_reviewing`, within `timeout_s`), with the review actions those of `row_docs` (None:
    none read) offer, a per-item decision no person its item's list admits may review
    refusing each, and with `with_kinds` the kinds each waits for (`_set_kinds`)."""
    reviewing, unreviewed = await _reviewing(
        org, decisions, reviews, records.held, judge=row_docs is not None, timeout_s=timeout_s
    )
    reviews = reviews._replace(unreviewed=unreviewed)
    await _apply_reviews(
        org,
        out,
        decisions,
        reviews,
        with_reviews=with_reviews,
        row_docs=row_docs,
        rederiving=rederiving,
        reviewing=reviewing,
    )
    if with_kinds and reviews.records is not None:
        await _set_kinds(org, out, decisions, reviews, reviewing, records.unadmitted)
    if review_item is not None:
        for row in decisions:
            mid = str(_field(row, "memory_id"))
            if mid not in out or not out[mid].review_actions:
                continue
            active = records.held.get(mid)
            out[mid].review_record_version = review_record_stamp(active)
            if "correct" in (out[mid].review_actions or ()):
                out[mid].review_text = _review_text(row, active, review_item)


async def _reviewing(
    org: str,
    decisions: Sequence[Row],
    reviews: _Reviews,
    held: Mapping[str, ActiveRecord],
    *,
    judge: bool,
    timeout_s: float | None,
) -> tuple[frozenset[str], frozenset[str]]:
    """The memory ids of the decisions the caller reviews as a writer does: each of a
    namespace they write (a mirror's grants read on its collection), and each per-item
    decision, read in a mirror, whose item they took part in, judged on the item its
    active record `held` governs from (`decision_review_rights.reviewers`); and with
    `judge`, of the other per-item decisions, those no person the list of their item
    admits may review. The mirrors' reads run within `timeout_s` together. A read that
    fails, or runs past the bound, reviews none of that mirror's decisions and claims no
    reviewer missing, named in `degraded`."""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    writing: set[str] = set()
    by_mirror: dict[str, dict[str, str]] = {}
    for r in decisions:
        ns, mid = str(_field(r, "namespace")), str(_field(r, "memory_id"))
        if ns in reviews.writable:
            writing.add(mid)
        elif is_mirror_name(ns) and (active := held.get(mid)) is not None:
            by_mirror.setdefault(ns, {})[mid] = decision_mirror.governing_item(active.record)
    unreviewed: set[str] = set()
    for mirror, items in by_mirror.items():
        try:
            took, nobody = await _bounded(
                decision_review_rights.reviewers(
                    org,
                    mirror,
                    items,
                    writes=False,
                    spellings=reviews.ids.spellings,
                    keys=reviews.ids.keys,
                    judge=judge,
                ),
                _left(deadline),
            )
        except Exception as e:  # noqa: BLE001 — a read is served, offering no action on them
            degradations.partial("decision_trust", "reviewers_unread", e)
            continue
        writing |= took
        unreviewed |= nobody
    return frozenset(writing), frozenset(unreviewed)


def _set_check_flags(
    out: Mapping[str, TrustFields],
    own: Mapping[str, LineageEdge | None],
    mined: Mapping[str, Row],
    edges: Mapping[MemoryKey, list[LineageEdge]],
    versions: Versions,
    files: Mapping[DocAddress, int],
) -> None:
    """Each mined decision's check flags in `out`: those its speaking edge (`own`) serves,
    judged by the edge that stated its text, with the recording `files` of its meeting."""
    for mid, edge in own.items():
        if edge is not None and mid in out:
            key = _stored_key(mined[mid])
            stating = versions.edge(mid, key, edges.get(key, []), stated=True)
            t = out[mid]
            t.check_flags = check_flags_out(edge, stating, t.confirmation, files=files)


def _left(deadline: float | None) -> float | None:
    """The time a read has left until `deadline`; None for no bound."""
    return None if deadline is None else deadline - time.monotonic()


async def _versions_round(
    org: str,
    edges: dict[MemoryKey, list[LineageEdge]],
    active: Mapping[MemoryKey, str],
    timeout_s: float | None,
) -> tuple[dict[MemoryKey, list[LineageEdge]], Versions]:
    """`edges` with their `Versions` (`edge_versions`), read under `timeout_s` when an edge
    names a version. A read that fails or runs past its bound leaves out the edges of each
    key whose edges name versions, as its sources cannot be told from a proposal's edge,
    and names `decision_trust: edges_unread` in `degraded`."""
    if not any(names_versions(es) for es in edges.values()):
        return edges, Versions(active, {})
    try:
        return edges, await _bounded(edge_versions(org, edges, active), timeout_s)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "edges_unread", e)
        return {k: es for k, es in edges.items() if not names_versions(es)}, Versions(active, {})


async def _people_only(
    org: str, decisions: Sequence[Row], *, with_addresses: bool, timeout_s: float | None
) -> dict[str, TrustFields]:
    """The trust fields of a read that wants the people fields alone: each decision's
    people (`_records_round`, beside the head read a row that waits for its shared row
    needs, `_shared_read`), with no edge, review or document read, marked `people_only`,
    so `apply_trust` sets the people alone: its origin is '', since none was worked out."""
    records = await _records_round(
        org,
        decisions,
        with_addresses=with_addresses,
        timeout_s=timeout_s,
        served=_shared_read(org, decisions, timeout_s),
    )
    out: dict[str, TrustFields] = {}
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        out[mid] = t = TrustFields(origin="", people_only=True)
        if mid in records.people:
            t.people, t.people_addresses = records.people[mid]
            t.people_class = records.held[mid].source_class
    return out


class ActiveRecord(NamedTuple):
    """A decision's active record, its writer's: its id, its fields, its people fields as
    `read_people` serves them, its stored version, and the class it stores ('' for a
    record that stores none), by which its people are read as its text is
    (`decision.read_class`)."""

    record_id: str
    record: dict[str, Any]
    people: People
    writer_agent: str
    version: int
    source_class: str

    @classmethod
    def of(cls, rec: DecisionRecord) -> ActiveRecord:
        """The active record `rec` as read."""
        fields = parse_record_json(rec.record_json)
        agent = rec.identity[0]
        people = read_people(fields, writer_agent=agent)
        return cls(str(rec.record_id), fields, people, agent, rec.version, rec.source_class)


def review_record_stamp(active: ActiveRecord | None) -> str:
    """A change in grants can select another record with the same version.
    Bind the check to both fields without exposing the record ID."""
    if active is None:
        return "absent"
    return served_content_sha256([active.record_id, str(active.version)])


def _review_text(row: Row, active: ActiveRecord | None, item: str) -> DecisionReviewText | None:
    """Only the record for the row and source the caller just read. A rewrite can
    replace the statement or move the record between these two reads."""
    if active is None or not isinstance(row, MemoryRow):
        return None
    record = active.record
    if (not item and scope_value(record)) or item != decision_mirror.governing_item(record):
        return None
    if memory_value(record, proposed=PROPOSED_TAG in (row.tags or ())) != row.value:
        return None
    return DecisionReviewText(
        outcome=str(record.get("outcome") or ""),
        reasoning=str(record.get("reasoning") or ""),
        alternatives=alternatives(record),
    )


class _Records(NamedTuple):
    """What the read of the decisions' active records found."""

    active: dict[MemoryKey, str]  # key -> its active record's id
    people: dict[str, tuple[People, PeopleAddresses | None]]  # memory_id -> its people
    held: dict[str, ActiveRecord]  # memory_id -> its active record
    # The per-item decisions whose owner the list of their item no longer admits.
    unadmitted: frozenset[str] = frozenset()


async def _records_round(
    org: str,
    decisions: Sequence[Row],
    *,
    served: Awaitable[Mapping[str, Row]],
    with_addresses: bool,
    timeout_s: float | None,
    editing: bool = False,
) -> _Records:
    """The active record of each decision, its writer's: its id, the version a mined
    decision's sources speak by (`own_edge`), and its people fields as `read_people` serves
    them, with `with_addresses` their addresses for the reader (one lookup for the page,
    `served_addresses`): one record read per namespace, side by side, then the address
    lookup, all within `timeout_s`. Each is read under the key it is stored under
    (`_stored_key`): a record is stored in its namespace, and the read runs under that
    namespace's label scope, as `label_scope.where_stored` scopes a read at stored names. A
    scope built for a derived shadow's own name holds none of its label sets and admits
    every row of it. The record found at a key and writer is that writer's live row's at the
    key, whatever its id, so a row takes it only when the record is its own: a row that
    waits for its shared row (`_waits_for_shared`) takes it only where the head read
    `served` awaits, beside the record reads, finds it may (`_shared_served`), and a record
    no row takes serves no address lookup or owner check. A decision whose record was not
    found or not taken is absent. A record read that fails, or runs past its bound, finds
    none and names `decision_trust: people_unread` in `degraded`; an address lookup that
    does serves no address (`decision_people: person_unread`). A per-item decision, read in
    a mirror, serves as a name alone an owner the list of its item no longer admits
    (`decision_review_rights.served_owners`)."""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    by_ns: dict[str, dict[tuple[str, str, str, str], list[str]]] = {}
    for r in decisions:
        ns, agent, user_id, session_id, key = _stored_key(r)
        at = by_ns.setdefault(ns, {}).setdefault((agent, user_id, session_id, key), [])
        at.append(str(_field(r, "memory_id")))
    waiting = {str(_field(r, "memory_id")) for r in decisions if _waits_for_shared(r)}
    found, takes = await asyncio.gather(
        _record_reads(org, by_ns, timeout_s=timeout_s, editing=editing),
        served,
    )
    if found is None:
        return _Records({}, {}, {})
    active: dict[MemoryKey, str] = {}
    held: dict[str, ActiveRecord] = {}
    mirrored: dict[str, dict[str, ActiveRecord]] = {}
    for ns, records in found.items():
        for rec in records:
            at = by_ns[ns].get((*rec.identity, rec.memory_key), [])
            mids = [m for m in at if m not in waiting or m in takes]
            if mids:
                active[(ns, *rec.identity, rec.memory_key)] = rec.record_id
            for mid in mids:
                held[mid] = ActiveRecord.of(rec)
                if is_mirror_name(ns):
                    mirrored.setdefault(ns, {})[mid] = held[mid]
    unadmitted = await _serve_owners(org, held, mirrored, timeout_s=_left(deadline))
    people = {mid: a.people for mid, a in held.items()}
    if not with_addresses:
        return _Records(active, {mid: (p, None) for mid, p in people.items()}, held, unadmitted)
    addresses = await served_addresses(org, list(people.values()), timeout_s=_left(deadline))
    return _Records(
        active,
        {mid: (p, a) for (mid, p), a in zip(people.items(), addresses, strict=True)},
        held,
        unadmitted,
    )


async def _record_reads(
    org: str,
    by_ns: Mapping[str, Mapping[tuple[str, str, str, str], Sequence[str]]],
    *,
    timeout_s: float | None,
    editing: bool,
) -> dict[str, list[DecisionRecord]] | None:
    """Namespace -> the active records of the keys `by_ns` holds under it, one read per
    namespace, side by side, each within `timeout_s`; with `editing`, read as the caller's
    own write. None when a read fails or runs past its bound, named
    `decision_trust: people_unread` in `degraded`."""
    names = sorted(by_ns)
    try:
        # Once the preceding writer releases the key, a replica can still have the
        # previous record. The edit needs the owner the writer just stored.
        with own_write_reads() if editing else nullcontext():
            found = await asyncio.gather(
                *(
                    _bounded(
                        active_decision_records(org, ns, sorted({w[3] for w in by_ns[ns]})),
                        timeout_s,
                    )
                    for ns in names
                )
            )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "people_unread", e)
        return None
    return dict(zip(names, found, strict=True))


async def _serve_owners(
    org: str,
    held: dict[str, ActiveRecord],
    mirrored: Mapping[str, Mapping[str, ActiveRecord]],
    *,
    timeout_s: float | None,
) -> frozenset[str]:
    """Set in `held` the people of each per-item decision of `mirrored` (a mirror -> its
    decisions' active records, by memory id) as a read serves them
    (`decision_review_rights.served_owners`), the mirrors judged within `timeout_s`
    together; the ids whose owner the list of their item was judged to refuse. A mirror
    whose judgement runs past the bound serves each owner as a name alone and claims no
    refusal, named in `degraded`."""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    refused: set[str] = set()
    for mirror, records in mirrored.items():
        asked = {mid: (a.record, a.people) for mid, a in records.items()}
        try:
            served, unadmitted = await _bounded(
                decision_review_rights.served_owners(org, mirror, asked), _left(deadline)
            )
        except TimeoutError as e:
            degradations.partial("decision_people", "owners_unjudged", e)
            served = {mid: decision_review_rights.name_alone(p) for mid, (_, p) in asked.items()}
            unadmitted = frozenset()
        for mid, people in served.items():
            held[mid] = held[mid]._replace(people=people)
        refused |= unadmitted
    return frozenset(refused)


async def _proposal_round(
    org: str, decisions: Sequence[Row], *, timeout_s: float | None
) -> dict[str, Proposal]:
    """memory_id -> the pending proposed revision of each decision, its own identity's,
    the latest said: one read per namespace, side by side, each under `timeout_s`. A read
    that fails leaves every revision out and names `decision_trust: proposals_unread` in
    `degraded`. A live row of the identity under the namespace and one under its derived
    shadow each take the revision stored under the namespace's key
    (`decision_proposals.stored_key`); a person's kept version takes none, since a
    revision is proposed over the shared version (`_kept`)."""
    by_ns: dict[str, dict[MemoryKey, list[str]]] = {}
    for r in decisions:
        if _kept(r):
            continue
        key = _stored_key(r)
        by_ns.setdefault(key[0], {}).setdefault(key, []).append(str(_field(r, "memory_id")))
    names = sorted(by_ns)
    try:
        found = await asyncio.gather(
            *(
                _bounded(
                    decision_proposals.pending_of(org, ns, sorted({k[4] for k in by_ns[ns]})),
                    timeout_s,
                )
                for ns in names
            )
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "proposals_unread", e)
        return {}
    out: dict[str, Proposal] = {}
    for ns, pending in zip(names, found, strict=True):
        for proposals in pending.values():
            for p in proposals:
                for mid in by_ns[ns].get(p.key, ()):
                    out.setdefault(mid, p)
    return out


class RevisionDoc(NamedTuple):
    """The document that stated a proposed revision: its origin, and its facts where they
    were read and the caller may read it."""

    origin: str
    facts: ItemFacts | None


async def revision_docs(
    org: str,
    proposals: Iterable[Proposal],
    edges: Mapping[MemoryKey, Sequence[LineageEdge]],
    page: set[str],
) -> dict[DocAddress, RevisionDoc]:
    """The documents that stated `proposals`, by address: each one's origin from an edge
    of the decision at its address, else from its head (`fallback_origins`), and its
    facts in a namespace the caller reads (those of `page` included). A read that fails
    leaves the facts out, named in `degraded`."""
    addresses = {(p.doc_namespace, p.source_uri) for p in proposals}
    if not addresses:
        return {}
    known = {e.address: e.origin for held in edges.values() for e in held}
    cited: dict[str, set[str]] = {}
    for ns, uri in addresses:
        cited.setdefault(ns, set()).add(uri)
    unknown = {f"{ns}\n{uri}": (ns, [uri]) for ns, uri in addresses if (ns, uri) not in known}
    try:
        docs, origins = await asyncio.gather(
            cited_documents(org, cited, page, with_facts=True, for_emails=False),
            fallback_origins(org, unknown) if unknown else skipped({}),
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "item_facts_unread", e)
        docs, origins = CitedDocs(set(), {}, set(cited)), {}
    return {
        (ns, uri): RevisionDoc(
            known.get((ns, uri)) or origins.get(f"{ns}\n{uri}", "document"),
            docs.facts.get((ns, uri)) if ns in docs.readable else None,
        )
        for ns, uri in addresses
    }


def revision_out(
    p: Proposal, active: ActiveRecord | None, doc: RevisionDoc | None
) -> ProposedRevisionOut:
    """The served form of the pending proposed revision `p` of a decision whose active
    record is `active`: stale when that record is no longer the one it was proposed over
    (or was not read), with its changes against that record and its document's title, link
    and quotes where the caller reads it."""
    facts = doc.facts if doc is not None else None
    origin = doc.origin if doc is not None else "document"
    current = active.record if active is not None else {}
    agent = active.writer_agent if active is not None else p.key[1]
    changes = revision_changes(current, parse_record_json(p.record_json), writer_agent=agent)
    return ProposedRevisionOut(
        proposed_revision_id=p.proposal_id,
        base_record_id=p.base_record_id,
        said_at=p.said_at,
        stale=active is None or active.record_id != p.base_record_id,
        source=RevisionSource(
            title=facts.title if facts is not None else "",
            origin=cast(Origin, origin if origin in MINED_ORIGINS else "document"),
            link=(facts.recording_link or facts.source_link) if facts is not None else "",
        ),
        quotes=[quote_out(origin, "", q, facts, doc_readable=facts is not None) for q in p.quotes],
        changes=[
            RevisionChange(field=cast(RevisionField, f), current=a, proposed=b)
            for f, a, b in changes
        ],
    )


def masked_revision(rev: ProposedRevisionOut | None) -> ProposedRevisionOut | None:
    """`rev` as an answer that serves no words of the decision shows it: the changed
    fields named with no text, and each quote with no text."""
    if rev is None:
        return None
    return rev.model_copy(
        update={
            "changes": [c.model_copy(update={"current": "", "proposed": ""}) for c in rev.changes],
            "quotes": [q.model_copy(update={"text": ""}) for q in rev.quotes],
        }
    )


def keep_item_words(
    model: Any,
    *,
    quoted: DocAddress | None,
    stated: DocAddress | None,
    mirror: str,
    item: str,
) -> None:
    """Keep on `model`, a per-item decision of `mirror` as a read serves it, the words of
    `item`, the item it governs from, alone (`decision_mirror.said_in_item`): its quotes
    and check flags only when the document its quote was read from (`quoted`) is that
    item (`decision_mirror.withhold_words`), and its proposed revision's source title and
    link, quotes and changed text only when the revision was stated there (`stated`).
    A revision stated in another item, whose list did not admit the caller, keeps its
    source's origin, its quotes' said times and the fields it changes."""
    if not decision_mirror.said_in_item(quoted, mirror, item):
        decision_mirror.withhold_words(model)
    rev = getattr(model, "proposed_revision", None)
    if rev is not None and not decision_mirror.said_in_item(stated, mirror, item):
        quotes = [QuoteOut(text="", said_at=q.said_at) for q in rev.quotes]
        source = RevisionSource(origin=rev.source.origin)
        model.proposed_revision = masked_revision(
            rev.model_copy(update={"source": source, "quotes": quotes})
        )


async def _set_revisions(
    org: str,
    out: Mapping[str, TrustFields],
    decisions: Sequence[Row],
    proposals: Mapping[str, Proposal],
    active: Mapping[str, ActiveRecord],
    edges: Mapping[MemoryKey, Sequence[LineageEdge]],
    page: set[str],
) -> None:
    """Each served decision's pending proposed revision (`revision_out`)."""
    held = {mid: p for mid, p in proposals.items() if mid in out}
    docs = await revision_docs(org, held.values(), edges, page)
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        p = held.get(mid)
        if p is not None:
            stated = (p.doc_namespace, p.source_uri)
            out[mid].proposed_revision = revision_out(p, active.get(mid), docs.get(stated))
            out[mid].revision_source = stated


async def owners_left(org: str, rows: Sequence[Row]) -> frozenset[str]:
    """The memory ids among `rows` (MemoryRows, or head dicts with `tags`) a read names
    `owner_inactive` on, the rows the queue's kind lists and its worklist entry counts: an
    open decision (`decision_schema.outcome_open`) carrying an owner tag of a person whose
    account was deactivated or removed. A row stored in its namespace's derived shadow is
    never one, since decision.review corrects no decision stored there
    (`RowFacts.stored_apart`). Nor is one that is `high` or handed over without its
    `sensitivity` (`_value_withheld`): `owner_unadmitted` judges such a decision's owner
    by its item's list whether or not the owner left. The directory is read only when an
    open row of another sensitivity, outside the shadow, carries an owner tag; a read
    that fails answers none, named in `degraded`."""
    owned: dict[str, set[str]] = {}
    for r in rows:
        if is_shadow(str(_field(r, "namespace") or "")) or _value_withheld(r):
            continue
        tags = {str(t) for t in _field(r, "tags") or ()}
        ends = (as_aware_utc(_field(r, "expires_at")), as_aware_utc(_field(r, "valid_to")))
        if any(t.startswith(OWNER_TAG) for t in tags) and outcome_open(tags, *ends):
            owned[str(_field(r, "memory_id"))] = tags
    if not owned:
        return frozenset()
    try:
        left = set((await decision_owners.inactive_keys(org)).owner_tags)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "owners_unread", e)
        return frozenset()
    return frozenset(mid for mid, tags in owned.items() if tags & left)


async def _set_kinds(
    org: str,
    out: Mapping[str, TrustFields],
    decisions: Sequence[Row],
    reviews: _Reviews,
    reviewing: Collection[str],
    unadmitted: Collection[str],
) -> None:
    """Each served decision's review kinds, where its records were read: a mined one no
    person confirmed, a people lead, a pending proposed revision, and to a person who
    settles it (`reviewing`: a writer of its namespace, or of a per-item decision's
    collection, or a person who took part in its item) an open decision whose owner left,
    unless it is `high` (`owners_left`), and a per-item decision whose owner its item's
    list no longer admits (`unadmitted`), unless `owner_inactive` names it: any other
    reader is not shown who left. A person's kept version waits for none (`_kept`)."""
    left = await owners_left(
        org, [r for r in decisions if str(_field(r, "memory_id")) in reviewing]
    )
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        t = out.get(mid)
        if t is None or mid not in reviews.facts:
            continue
        status = reviews.facts[mid].status
        t.review_kinds = (
            list(
                row_kinds(
                    unconfirmed=unconfirmed_kind(t.origin, t.confirmation.state) != "",
                    lead=t.lead,
                    proposed=t.proposed_revision is not None,
                    owner_inactive=mid in left,
                    owner_unadmitted=mid in unadmitted and mid in reviewing and mid not in left,
                )
            )
            if status == "active" and not _kept(r)
            else []
        )


async def skipped[T](value: T) -> T:
    """The slot of a read a gather does not make: answers `value`."""
    return value


async def _review_round(
    org: str,
    decisions: Sequence[Row],
    *,
    with_reviews: bool,
    actions: bool,
    timeout_s: float | None,
) -> _Reviews:
    """The review records of every decision, the heads of the rows served without the
    columns the fold reads, with `with_reviews` or `actions` the namespaces the caller may
    write, and with `actions` the caller's spellings, side by side; a failed read is named
    in `degraded`. A row whose head was not read is left out of the facts, and so is one
    whose records `_records_of` read again and could not. A row stored in a derived shadow
    folds only the records made on its versions the request reads, the one it was served
    always among them (`_records_of`)."""
    lacking = [r for r in decisions if _lacks_facts(r)]
    namespaces = sorted({str(_field(r, "namespace")) for r in decisions})
    actor = deciding_actor() if actions else ""
    heads_read = asyncio.ensure_future(
        _bounded(guidance_heads([(org, *_key(r)) for r in lacking]), timeout_s)
    )
    heads, records, writable, ids = await asyncio.gather(
        heads_read,
        _records_of(org, decisions, heads_read, timeout_s=timeout_s),
        _bounded(_roles(org, namespaces, admin=actions), timeout_s)
        if with_reviews or actions
        else skipped((set[str](), set[str](), True)),
        _bounded(caller_ids(org, actor), timeout_s),
        return_exceptions=True,
    )
    roles_read = True
    if isinstance(ids, BaseException):
        degradations.partial("decision_trust", "roles_unread", ids)
        ids, roles_read = CallerIds(), False
    if isinstance(heads, BaseException):
        degradations.partial("decision_trust", "heads_unread", heads)
        heads = {}
    unread: frozenset[str] = frozenset()
    if isinstance(records, BaseException):
        degradations.partial("decision_trust", "review_records_unread", records)
        records = None
    else:
        records, unread = records
    administered: set[str] = set()
    if isinstance(writable, BaseException):
        degradations.partial("decision_trust", "roles_unread", writable)
        writable, roles_read = set(), False
    else:
        writable, administered, complete = writable
        roles_read = roles_read and complete
    found: dict[str, RowFacts] = {}
    unfolded = False
    for r in decisions:
        merged: Row = r
        if str(_field(r, "memory_id")) in unread:
            continue  # its records went unread (`_records_of` named them)
        if _lacks_facts(r):
            head = heads.get((org, *_key(r)))
            if not head:
                unfolded = True
                continue
            merged = {**r, **head}
        found[str(_field(r, "memory_id"))] = row_facts(merged)
    if unfolded and records is not None:
        # A row whose head was not read keeps the unconfirmed default, never a confirmation
        # folded from the columns it lacks, and the read says its records went unread.
        degradations.partial("decision_trust", "review_records_unread")
    caller = trust.fold_principal(actor)
    return _Reviews(
        found,
        records,
        frozenset(writable),
        frozenset(administered),
        caller,
        ids,
        roles_read,
    )


async def _records_of(
    org: str,
    decisions: Sequence[Row],
    heads_read: asyncio.Future[dict[Any, dict[str, Any]]],
    *,
    timeout_s: float | None,
) -> tuple[decision_reviews.RecordsRead, frozenset[str]]:
    """The records of `decisions`, those of a row stored in a derived shadow read only where
    made on the version it was served or on one of its versions the request's label scope
    admits (`decision_reviews.records_of`'s `apart`), and the memory ids whose records went
    unread. The statement is sent at once, with each row's own version, within `timeout_s`;
    past it, or failing, the read fails. A row served without the columns the fold reads
    is folded on its head's in their place, so once `heads_read` answers, the records of
    such a row whose head is another version are read again with the head's, within what
    is left of `timeout_s`: past it, or failing, only those rows' records go unread, named
    in `degraded`, and the others keep the first read. A row whose head was not read keeps
    the first read, and the fold leaves it out (`_review_round`)."""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    pairs = [(str(_field(r, "namespace")), str(_field(r, "memory_id"))) for r in decisions]
    shadowed = [r for r in decisions if is_shadow(_key(r)[0])]
    read = await _bounded(
        decision_reviews.records_of(
            org, pairs, apart=[_apart(r, _field(r, "version")) for r in shadowed]
        ),
        timeout_s,
    )
    lacking = [r for r in shadowed if _lacks_facts(r)]
    if not lacking:
        return read, frozenset()
    await asyncio.wait([heads_read])
    if heads_read.cancelled() or heads_read.exception() is not None:
        return read, frozenset()
    heads = heads_read.result()
    moved = [
        _apart(r, head.get("version"))
        for r in lacking
        if (head := heads.get((org, *_key(r))))
        and int(head.get("version") or 0) != int(_field(r, "version") or 0)
    ]
    if not moved:
        return read, frozenset()
    ids = [a.memory_id for a in moved]
    left = None if deadline is None else deadline - time.monotonic()
    try:
        if left is not None and left <= 0:
            raise TimeoutError("no time left to read the moved rows' records again")
        again = await _bounded(
            decision_reviews.records_of(
                org, [(a.namespace, a.memory_id) for a in moved], apart=moved
            ),
            left,
        )
    except Exception as e:  # noqa: BLE001 — the moved rows go unread, never the whole page
        degradations.partial("decision_trust", "review_records_unread", e)
        return read, frozenset(ids)
    return read.with_read(again, ids), frozenset()


def _apart(row: Row, version: Any) -> decision_reviews.Apart:
    """The shadow row `row` as `decision_reviews.records_of` reads its records, served at
    `version`."""
    return decision_reviews.Apart(*_key(row), str(_field(row, "memory_id")), int(version or 0))


async def _roles(
    org: str, namespaces: Sequence[str], *, admin: bool
) -> tuple[set[str], set[str], bool]:
    """The namespaces the caller may write (a review's reason and note are theirs alone),
    with `admin` those they administer (a namespace admin reopens another person's mark),
    and whether every grant was read, by the names the decisions are stored under. A
    mirror, which opens to no token, is judged by the grants on its collection, whose
    per-item decisions it holds, and a derived shadow, which opens to none either, by the
    grants on its namespace. A grant that cannot be read answers no, named in
    `degraded`."""
    homes = await asyncio.gather(
        *(decision_mirror.collection_of(org, target_of(ns)) for ns in namespaces)
    )

    async def reach(role: Role) -> list[bool | None]:
        return await asyncio.gather(*(row_reach(org, ns, role) for ns in homes))

    not_admin: list[bool | None] = [False] * len(namespaces)
    with keeping_unverified():
        writes, admins = await asyncio.gather(
            reach(Role.WRITER), reach(Role.ADMIN) if admin else skipped(not_admin)
        )
    unread = None in writes or None in admins
    if unread:
        degradations.partial("decision_trust", "roles_unread")
    return (
        {ns for ns, r in zip(namespaces, writes, strict=True) if r},
        {ns for ns, r in zip(namespaces, admins, strict=True) if r},
        not unread,
    )


async def _apply_reviews(
    org: str,
    out: Mapping[str, TrustFields],
    decisions: Sequence[Row],
    reviews: _Reviews,
    *,
    with_reviews: bool,
    row_docs: Mapping[str, CitedFacts] | None,
    rederiving: Collection[str] | None = (),
    reviewing: Collection[str] = (),
) -> None:
    """Each served decision's confirmation, folded from its records and its attestation,
    with `with_reviews` the records themselves, and with `row_docs` (a read with actions:
    each mined decision's cited document's facts, absent where they went unread) the
    review actions the caller may take, every one refused for a decision of `rederiving`
    (memory ids) and for one no person may review (`reviews.unreviewed`). `reviewing`: the
    decisions the caller reviews as a writer does (`_reviewing`). An unread or over-cap
    read leaves the decision unconfirmed and offering nothing, and names itself in
    `degraded`, never read as a fact; a mined decision whose document's facts went unread
    or whose pending re-derivation rows did (`rederiving` None), or a read of the caller's
    roles or spellings that failed, offers nothing too. A person's kept version of a
    decision offers nothing and refuses nothing: decision.review acts on the shared
    version, as the review queue serves it, never on a kept one."""
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        t = out.get(mid)
        facts = reviews.facts.get(mid)
        if t is None:
            continue
        if row_docs is not None:
            t.offer_nothing()
        if reviews.records is None or facts is None:
            continue
        try:
            records = adopted(reviews.records.get(mid), facts)
        except decision_reviews.RecordsTooMany:
            degradations.partial("decision_trust", "review_records_over_cap")
            continue
        t.confirmation = derive_confirmation(
            records, current_sha256=facts.current_sha256, head_actor=facts.head_actor
        )
        ns = str(_field(r, "namespace"))
        if with_reviews:
            # Reasons and notes go to writers of the namespace (of a mirror's collection)
            # alone, never to a participant who reviews a per-item decision.
            writer = ns in reviews.writable
            found = await review_versions(org, r, _correction_hashes(records))
            t.reviews = [
                ReviewEntry.of(rec, writer=writer, texts=found.texts, copied=found.copied)
                for rec in records
            ]
        mined = t.origin in MINED_ORIGINS
        if (
            row_docs is not None
            and reviews.roles_read
            and not _kept(r)
            and (not mined or (mid in row_docs and rederiving is not None))
        ):
            _offer(
                t,
                reviews,
                records,
                replace(
                    facts,
                    rederiving=bool(rederiving and mid in rederiving),
                    no_reviewer=mid in reviews.unreviewed,
                ),
                row_docs.get(mid),
                can_write=mid in reviewing,
                is_admin=ns in reviews.administered,
            )


def _offer(
    t: TrustFields,
    reviews: _Reviews,
    records: Sequence[ReviewRecord],
    row: RowFacts,
    doc: CitedFacts | None,
    *,
    can_write: bool,
    is_admin: bool,
) -> None:
    """Set the review actions `reviews.caller` may take on the decision `t` serves, with
    the sentence of each refusal naming only the caller's own emails and the source of a
    document `doc` the caller may read, and the caller's own standing review; accept and
    decline while it holds a proposed revision."""
    choice = review_choice(
        caller=reviews.caller,
        ids=reviews.ids,
        can_write=can_write,
        is_admin=is_admin,
        origin=t.origin,
        facts=doc.cited if doc is not None else None,
        row=row,
        records=records,
        revision=t.proposed_revision,
        source=doc.source if doc is not None else "",
    )
    t.review_actions, t.review_refusals = choice.actions, choice.refusals
    t.review_refusal_text = choice.refusal_text
    t.caller_participant, t.caller_review = choice.participant, choice.caller_review


def _correction_hashes(records: Sequence[ReviewRecord]) -> list[str]:
    return sorted(
        {h for r in records if r.action == "correct" for h in (r.sha256_before, r.sha256_after)}
    )


class ReviewTexts(NamedTuple):
    """What a decision's review records name by content hash: the decision's statement
    text at each (`texts`), and the class of each version copied from outside Loom, or
    `imported` for one that names no class (`copied`, `provenance.copied_of`), which a
    record of a decision rewritten in Loom since names. The fence wraps a record's two
    texts whatever class it names (`prompt_fence.UNTRUSTED_ANY_CLASS_FIELDS_UNDER`)."""

    texts: dict[str, str | None]
    copied: dict[str, str]


async def review_versions(org: str, row: Row, hashes: Sequence[str]) -> ReviewTexts:
    """content hash -> the decision's statement text at that hash, as memory.history
    serves that version: None for a version no longer there, one the caller's label scope
    leaves out or one the history guards hide, and every text None when the row or any of
    the versions reads `high`; and the class of each served version that was copied. The
    versions and the guards are read in the row's target, as memory.history reads them,
    whichever name the row is stored under: a label scope with a shadow as its target holds
    none of that shadow's label sets. A failed read answers every text None, named in
    `degraded`."""
    if not hashes:
        return ReviewTexts({}, {})
    unread = ReviewTexts(dict.fromkeys(hashes), {})
    if _field(row, "sensitivity") == "high":
        return unread
    from server.memory.app.curation import history_row
    from server.memory.app.past_time import history_guard
    from server.memory.store.history import versions_by_hashes
    from server.memory.store.rows import Identity

    stored, agent, user_id, session_id, memory_key = _key(row)
    ns = target_of(stored)
    identity = Identity(org=org, namespace=ns, agent=agent, user_id=user_id, session_id=session_id)
    try:
        found = await versions_by_hashes(identity, memory_key, hashes)
        guard = await history_guard(org, ns, memory_key, list(found.values()), int(time.time()))
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "review_texts_unread", e)
        return unread
    if any(v.sensitivity == "high" for v in found.values()):
        return unread
    texts, copied = dict(unread.texts), {}
    for sha, version in found.items():
        if guard.hides(version):
            continue
        value = history_row(version, guard, readable=set()).value
        texts[sha] = value if isinstance(value, str) or value is None else json.dumps(value)
        if cls := copied_of(version.source_class):
            copied[sha] = cls
    return ReviewTexts(texts, copied)


async def rederiving_of(
    org: str, rows: Iterable[Row], *, timeout_s: float | None = None
) -> frozenset[str] | None:
    """The memory ids of the mined decisions among `rows` whose remaining sources are
    stating a version again after a privacy removal; None when the read failed, and a
    mined decision then offers no review action, on a trust read (`_apply_reviews`) as on
    the review queue's page. Each is read under the key its rows are stored under
    (`_stored_key`), as decision.review reads it. `timeout_s` bounds the read: past it the
    read failed."""
    keys: dict[MemoryKey, list[str]] = {}
    for r in rows:
        if is_mined(r):
            keys.setdefault(_stored_key(r), []).append(str(_field(r, "memory_id")))
    try:
        found = await _bounded(decision_rederivations.pending_of(org, list(keys)), timeout_s)
    except Exception as e:  # noqa: BLE001 — a failed read degrades the flag, never the read
        degradations.partial("decision_trust", "rederiving_unread", e)
        return None
    return frozenset(mid for k in found for mid in keys.get(k, ()))


async def _read_round(
    org: str,
    mined: Mapping[str, Row],
    cited: Mapping[str, set[str]],
    page: set[str],
    *,
    with_facts: bool,
    for_emails: bool,
    timeout_s: float | None,
) -> tuple[dict[MemoryKey, list[LineageEdge]], CitedDocs]:
    """The edges of the extractor's rows and, for their quotes and their participants, the
    `CitedDocs` of the documents `cited` names (namespace -> source uris), read side by
    side; a failed read answers empty. The edges are read, and keyed, under the key each
    row is stored under (`_stored_key`), where the extractor writes them."""
    keys = list(dict.fromkeys(_stored_key(r) for r in mined.values()))
    edges, docs = await asyncio.gather(
        _bounded(decision_sources.edges_of_decisions(org, keys), timeout_s)
        if keys
        else skipped({}),
        _bounded(
            cited_documents(org, cited, page, with_facts=with_facts, for_emails=for_emails),
            timeout_s,
        ),
        return_exceptions=True,
    )
    if isinstance(edges, BaseException):
        degradations.partial("decision_trust", "edges_unread", edges)
        edges = {}
    if isinstance(docs, BaseException):
        # Unread is unreadable: a foreign document's facts and links are withheld.
        degradations.partial("decision_trust", "item_facts_unread", docs)
        docs = CitedDocs(set(), {}, set(cited))
    return edges, docs


def folded_count(edges: Iterable[LineageEdge]) -> int:
    """How many of a decision's sources were folded past the lineage cap: its live and
    kept edges with stance `folded`."""
    return sum(1 for e in edges if e.stance == "folded" and e.state in SUPPORTING_STATES)


def _edge_fields(
    edge: LineageEdge, facts: Mapping[DocAddress, ItemFacts], readable: set[str]
) -> TrustFields:
    """The trust fields an extractor row's own edge gives: with a quote, the quoted
    document's title and address when its facts were read and the caller may read it."""
    t = TrustFields(origin=edge.origin, source_gone=source_gone_of(edge))
    if not edge.quotes:
        return t
    doc = facts.get(edge.address)
    doc_readable = edge.doc_namespace in readable
    t.quote = quote_out(edge.origin, edge.section, edge.quotes[0], doc, doc_readable=doc_readable)
    if doc is not None and doc_readable:
        t.source_title, t.quote_source = doc.title, edge.address
    return t


def source_gone_of(edge: LineageEdge | None) -> bool:
    """Whether a mined decision's own edge says its document is gone while a person keeps
    it: kept with a removal cause, which every keep by the cascade, the backfill or
    memory.restore carries."""
    return edge is not None and edge.state == "kept" and edge.cause in REMOVAL_CAUSES


def _value_withheld(row: Row) -> bool:
    """Whether a read that writes no audit row serves `row` without its value: the row is
    `high`. A decision's people and the words its check flags mark are words of the
    decision, as its value is, so the model of such a row takes neither
    (`apply_page_trust`), as a review queue row serves neither. A mapping handed over
    without the `sensitivity` key is read as `high`: a caller that leaves the column out
    serves no word of a decision it cannot tell from a `high` one."""
    sensitivity = _field(row, "sensitivity")
    return sensitivity is None or sensitivity == HIGH


def without_words(t: TrustFields) -> TrustFields:
    """`t` for a read that leaves a `high` decision's value out and writes no audit row:
    no people, no check flag, the outcome quote without its text and the proposed
    revision without its words (`masked_revision`), as a review queue row serves a `high`
    decision. With no people, the row such a read serves keeps its own class, and its
    `use_guidance` is decided with no people lead, as it is with no check flag."""
    return replace(
        t,
        people=None,
        people_addresses=None,
        people_class="",
        lead=False,
        check_flags=[],
        quote=t.quote.model_copy(update={"text": ""}) if t.quote is not None else None,
        proposed_revision=masked_revision(t.proposed_revision),
    )


async def apply_page_trust(
    org: str,
    pairs: Sequence[tuple[BaseModel, Row]],
    *,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
    serves_high_value: bool = False,
) -> None:
    """Set the trust fields of each served model from its row (`trust_by_row`), computing
    only the fields the models declare (and `want` names): a page that serves no quote
    reads no cited document. The model of a `high` row, which a page serves without its
    value (`_value_withheld`), takes no people, so it keeps its own class, and no check
    flag (`without_words`). `serves_high_value` is for the read that serves each row's
    value and audits its read of a `high` one (memory.evidence): its model takes them
    all."""
    declared = declared_trust_fields(*{type(m) for m, _r in pairs})
    want = declared if want is None else declared & want
    found = await trust_by_row(org, [r for _m, r in pairs], want=want, timeout_s=timeout_s)
    for model, row in pairs:
        t = trust_of(found, row)
        if t is not None and not serves_high_value and _value_withheld(row):
            t = without_words(t)
        apply_trust(model, t)


def row_at(row: Row) -> RowAt:
    """The stored row `row` is: its name, writer, key and memory id."""
    return (*_key(row), str(_field(row, "memory_id")))


def trust_of(found: Mapping[RowAt, TrustFields], row: Row) -> TrustFields | None:
    """The trust fields `trust_by_row` read of `row`, if any."""
    return found.get(row_at(row))


async def trust_by_row(
    org: str,
    rows: Sequence[Row],
    *,
    with_links: bool = False,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
) -> dict[RowAt, TrustFields]:
    """The stored row (`row_at`) -> the trust fields of each decision among `rows`, as
    `trust_fields` reads them. `trust_fields` answers by memory id, and one id can name
    several stored rows on one page: a person's kept version in the derived shadow beside
    the shared row, and a copy a namespace restored into itself under another agent holds
    beside its original. So `rows` are read in calls that each hold one stored row of an
    id (`_id_rounds`), side by side, each within `timeout_s`: each row takes its own
    fields, those a read of it alone answers, never those of another writer's row or of
    one under the other name."""
    rounds = _id_rounds(rows)
    found = await asyncio.gather(
        *(
            trust_fields(org, part, with_links=with_links, want=want, timeout_s=timeout_s)
            for part in rounds
        )
    )
    return {
        row_at(r): t
        for part, fields in zip(rounds, found, strict=True)
        for r in part
        if (t := fields.get(str(_field(r, "memory_id")))) is not None
    }


def _id_rounds(rows: Sequence[Row]) -> list[list[Row]]:
    """`rows` in rounds that each hold one stored row (`row_at`) of a memory id, in order:
    one round for a page whose ids each name one stored row, a round more for each further
    stored row of an id, under the other name or of another writer. Two rows of one stored
    row share a round."""
    rounds: list[list[Row]] = []
    held: list[dict[str, RowAt]] = []  # each round's memory id -> its stored row
    for row in rows:
        at = row_at(row)
        n = next((n for n, ids in enumerate(held) if ids.get(at[-1], at) == at), len(rounds))
        if n == len(rounds):
            rounds.append([])
            held.append({})
        held[n][at[-1]] = at
        rounds[n].append(row)
    return rounds


async def apply_head_trust(org: str, pairs: Sequence[tuple[BaseModel, Mapping[str, Any]]]) -> None:
    """Set the trust fields of each served decision whose row names its identity and key
    but not its head (memory.related, memory.timeline): one head read of the decision
    rows for their memory ids, citations and the columns their confirmation is folded
    from, then one `trust_fields` call. A decision whose head was not read, a head the
    request may not read included (`guidance_heads`), is left without them."""
    decisions = [(m, r) for m, r in pairs if r.get("memory_type") == "decision"]
    if not decisions:
        return
    keys = [(org, *_key(r)) for _m, r in decisions]
    try:
        heads = await guidance_heads(keys)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "heads_unread", e)
        heads = {}
    rows: list[tuple[BaseModel, Row]] = [
        (model, {**heads[k], **{n: r[n] for n in _IDENTITY if n in r}, "memory_type": "decision"})
        for (model, r), k in zip(decisions, keys, strict=True)
        if k in heads
    ]
    await apply_page_trust(org, rows)


async def unread_row_origins(
    org: str, active: Mapping[MemoryKey, str]
) -> dict[MemoryKey, TrustFields]:
    """The trust fields of each extractor key of `active` (key -> its active record id)
    whose row was not read (a decision record whose writer's row is gone): the origin its
    speaking edge names among every edge of the key (`own_edge`), else `document`, so a
    mined decision never reads `recorded`. Other keys are absent. Never raises."""
    mined = [k for k in active if _mined_key(k)]
    if not mined:
        return {}
    try:
        edges = await decision_sources.edges_of_decisions(org, mined)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "edges_unread", e)
        edges = {}
    edges, versions = await _versions_round(org, edges, active, None)
    out: dict[MemoryKey, TrustFields] = {}
    for k in mined:
        edge = versions.edge(None, k, edges.get(k, ()))
        out[k] = TrustFields(origin=edge.origin if edge else "document")
    return out


def facts_of(t: TrustFields | None) -> DiscussionFacts | None:
    """What a decision's trust fields say of how far to rely on it; None for a row that
    is no decision (no trust fields)."""
    if t is None:
        return None
    state = t.confirmation.state
    return DiscussionFacts(
        unconfirmed=unconfirmed_kind(t.origin, state) != "",
        flags_open=bool(t.check_flags) and state not in ("confirmed", "corrected"),
        source_gone=t.source_gone,
        people_unconfirmed=t.lead,
    )


def guidance_head(row: Row) -> Mapping[str, Any]:
    """`row` as the guidance reads take it: a head dict as it is, a MemoryRow's dump with
    its live hash."""
    if isinstance(row, Mapping):
        return row
    return row.model_dump() | {"content_sha256": trust.row_content_sha256(row)}


class _GuidanceReads(NamedTuple):
    """Each head's code state, source state and event flag, aligned with the heads."""

    code: list[str]
    source: list[str]
    events: list[EventFlag | None]


async def _guidance_reads(
    org: str, heads: Sequence[Mapping[str, Any]], *, timeout_s: float, op: str
) -> _GuidanceReads:
    """The code states, source states and event flags of `heads`, side by side, each
    under `timeout_s`. A code or source read past its bound, or a source read that
    fails, leaves its states `unknown` and names `guidance_unread` under `op` in
    `degraded`. The other reads degrade on their own: a code read that fails reads
    `unknown` and names `use_guidance: code_state_unknown`, and an event read past its
    bound or failing reads no event and names `use_guidance: event_state_unknown`."""
    code, source, events = await asyncio.gather(
        asyncio.wait_for(guidance_code_states(org, heads), timeout_s),
        asyncio.wait_for(guidance_source_states(org, heads), timeout_s),
        guidance_event_flags(org, heads, timeout_s=timeout_s),
        return_exceptions=True,
    )
    unknown = ["unknown"] * len(heads)
    for failed in (code, source, events):
        if isinstance(failed, BaseException):
            degradations.partial(op, "guidance_unread", failed)
    return _GuidanceReads(
        unknown if isinstance(code, BaseException) else code,
        unknown if isinstance(source, BaseException) else source,
        [None] * len(heads) if isinstance(events, BaseException) else events,
    )


def _guided(
    head: Mapping[str, Any],
    code: str,
    source: str,
    event: EventFlag | None,
    t: TrustFields | None,
    upstream_state: str = "not_applicable",
) -> UseGuidance:
    """The guidance of `head` from its guidance reads, decided with its trust fields `t`
    and its upstream state."""
    return guidance_for_row(
        head,
        code_state=code,
        source_state=source,
        stage=memory_stage.row_stage(head),
        event_state="closed" if event else "not_applicable",
        upstream_state=upstream_state,
        discussion=facts_of(t),
    )


async def decision_guidance(
    org: str,
    rows: Sequence[Row],
    trust: Mapping[str, TrustFields],
    *,
    timeout_s: float,
    op: str,
) -> dict[str, UseGuidance]:
    """memory_id -> how to use each decision among `rows` (MemoryRows or head dicts),
    decided with its trust fields (`trust`, by memory_id): a lead to validate while no
    person confirmed a mined decision, and no source to recheck once its document is
    gone. A search hit's guidance also reads a dispute and the row's upstream
    state; these rows read neither (the review queue's page; a row read alone adds the
    upstream state its answer read, `RowTrust.guidance`). Never raises."""
    heads = [guidance_head(r) for r in rows if _field(r, "memory_type") == "decision"]
    if not heads:
        return {}
    reads = await _guidance_reads(org, heads, timeout_s=timeout_s, op=op)
    return {
        str(h["memory_id"]): _guided(h, code, source, event, trust.get(str(h["memory_id"])))
        for h, code, source, event in zip(
            heads, reads.code, reads.source, reads.events, strict=True
        )
    }


class RowTrust(NamedTuple):
    """A row read alone: its trust fields, and its guidance reads with the head they read
    when its use guidance is wanted; each None when the read serves none (a row that is
    no decision, or `fields` that name none)."""

    fields: TrustFields | None = None
    head: Mapping[str, Any] | None = None
    reads: _GuidanceReads | None = None

    def guidance(self, upstream_state: str = "not_applicable") -> UseGuidance | None:
        """The row's use guidance, decided with its upstream state as the same answer's
        `upstream_changes` read it (`upstream.RowUpstream.state`), so a row a memory it
        rests on changed reads `upstream_recheck_needed` as its search hit does; None
        when the read serves none."""
        if self.head is None or self.reads is None:
            return None
        (code,), (source,), (event,) = self.reads
        return _guided(self.head, code, source, event, self.fields, upstream_state)


def apply_row_trust(
    out: MemoryGetOutput | MemoryGetByIdOutput, read: RowTrust, *, upstream_state: str
) -> None:
    """Set what `row_trust` read on a single-row read's output: its trust fields
    (`apply_trust`) and its `use_guidance`, decided with the row's upstream state."""
    apply_trust(out, read.fields)
    out.use_guidance = read.guidance(upstream_state)


def _reads_trust(row: MemoryRow, want: frozenset[str] | None) -> bool:
    """Whether `row_trust` reads for `row`: a decision whose read wants a trust field."""
    return row.memory_type == "decision" and want != frozenset()


def row_trust(
    org: str,
    row: MemoryRow,
    fields: Sequence[str] | None = None,
    *,
    with_reviews: bool = False,
    guidance_op: str = "",
    review_item: str | None = None,
) -> Coroutine[Any, Any, RowTrust]:
    """For an edit by id, `review_item` names the source item that admitted the caller, or
    the empty string for a namespace decision. None requests no text.

    The read of the trust fields a `fields` whitelist serves (all without one) of a row
    read alone (memory.get, memory.get_by_id), its people fields among them, with the
    cited document's facts and the review actions the caller may take, and with
    `with_reviews` its review records; with `guidance_op`, the op name, the reads its use
    guidance is decided from too (`RowTrust.guidance`) when `fields` names it or is unset,
    run beside them. Nothing for a row that is no decision or a read that wants none of
    them. The request is priced as its decision shape when the call is made, not when the
    read runs: a shape noted inside a task `asyncio.gather` makes is lost to the request,
    so this is no coroutine function."""
    want = wanted_trust_fields(fields)
    if fields and "use_guidance" not in fields:
        guidance_op = ""
    if guidance_op and want is not None:
        want |= GUIDANCE_WIRE
    people = PEOPLE_WIRE.intersection(fields) if fields else PEOPLE_WIRE
    want = (TRUST_WIRE if want is None else want) | people
    if _reads_trust(row, want):
        audited = current_budget_shape() == "audited"
        shape = "decision_reviews" if with_reviews else "decision"
        note_budget_shape(f"audited_{shape}" if audited and not with_reviews else shape)
    return _row_trust(org, row, want, with_reviews, guidance_op, review_item)


async def _row_trust(
    org: str,
    row: MemoryRow,
    want: frozenset[str] | None,
    with_reviews: bool,
    guidance_op: str,
    review_item: str | None,
) -> RowTrust:
    if not _reads_trust(row, want):
        return RowTrust()
    # A writer stores the new row before its record. An edit must not pair the
    # new version with the preceding owner while the writer finishes.
    guard = (
        decision_record_lock(org, target_of(row.namespace), row.memory_key)
        if review_item is not None
        else nullcontext()
    )
    async with guard:
        found = trust_fields(
            org,
            [row],
            with_links=True,
            with_reviews=with_reviews,
            with_actions=True,
            want=want,
            review_item=review_item,
        )
        if not guidance_op:
            return RowTrust((await found).get(str(row.memory_id)))
        head = guidance_head(row)
        trust, reads = await asyncio.gather(
            found, _guidance_reads(org, [head], timeout_s=ROW_GUIDANCE_TIMEOUT_S, op=guidance_op)
        )
    return RowTrust(trust.get(str(row.memory_id)), head, reads)


__all__ = [
    "ACTION_WIRE",
    "ADDRESS_WIRE",
    "GUIDANCE_WIRE",
    "PEOPLE_WIRE",
    "ROW_GUIDANCE_TIMEOUT_S",
    "ROW_PEOPLE_WIRE",
    "TRUST_WIRE",
    "CallerIds",
    "CitedDocs",
    "CitedFacts",
    "DocAddress",
    "ReviewChoice",
    "ReviewOffer",
    "ReviewTexts",
    "RowAt",
    "RowTrust",
    "TrustFields",
    "Versions",
    "apply_head_trust",
    "apply_page_trust",
    "apply_row_trust",
    "apply_trust",
    "caller_ids",
    "check_flags_out",
    "cited_doc",
    "cited_documents",
    "cited_facts",
    "class_with_people",
    "decision_guidance",
    "declared_trust_fields",
    "edge_versions",
    "facts_of",
    "fallback_origins",
    "guidance_head",
    "is_mined",
    "own_edge",
    "quote_out",
    "recording_files",
    "rederiving_of",
    "review_choice",
    "review_offer",
    "review_versions",
    "row_at",
    "row_facts",
    "row_trust",
    "served_flags",
    "skipped",
    "source_gone_of",
    "speaking_documents",
    "took_part",
    "trust_by_row",
    "trust_fields",
    "trust_of",
    "unread_row_origins",
    "wanted_trust_fields",
    "without_words",
]

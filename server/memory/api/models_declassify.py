"""Wire models of `governance.declassify` and `governance.labelled_list`, and the label a
read of a labelled row answers (`LabelView`) (docs/architecture/labels.md).

A declassification removes namespaces from the labels and removals of selected rows of a
target: by item, by the run that wrote them, or by a filter. Every call is first a dry
run, whose `preview_sha256` the confirm sends back; a confirm whose selection changed is
refused 409 `PRECONDITION_FAILED`, reason `preview_changed`."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from server.core.content_tag import CONTENT
from server.core.label_scope import PERSON_ENTRY_PREFIX, LapseReason, RemovalRule
from server.core.naming import NAMESPACE_MAX_LEN
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.memory.domain.labels import ItemKind
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_HIDDEN
from server.operations.reply_shape import ReplyResume

# The most items, tags and namespaces one call names.
# not a setting: the input schema's bounds, which the SDKs and the dashboard are built on
ITEMS_MAX: Final = 1_000
TAGS_MAX: Final = 20  # not a setting: the input schema's bound
DROP_MAX: Final = 16  # not a setting: the input schema's bound
# A run id's bound, as `run.begin` applies it.
RUN_MAX: Final = 128  # not a setting: `run.begin`'s bound on the ids it stores
# The labelled lists read this far back at most, and by default this far.
LISTS_DAYS_MAX: Final = 90  # not a setting: the input schema's bound on `since`
LISTS_DAYS_DEFAULT: Final = 30
# The rows one page of a labelled list holds at most.
LIST_LIMIT_MAX: Final = 200  # not a setting: the input schema's bound on `limit`
# not a setting: the input schema's bound on `cursor`; a row's position with the longest
# stored namespace fits
CURSOR_MAX_CHARS: Final = 512

NamespaceName = Annotated[str, StringConstraints(min_length=1, max_length=NAMESPACE_MAX_LEN)]
# A run id; '' names the rows written in no run.
RunId = Annotated[str, StringConstraints(max_length=RUN_MAX)]
Tag = Annotated[str, StringConstraints(min_length=1, max_length=200)]

_ONE_SELECTOR = "Pick one of items, run or filter."
_LAPSED_RULE = "filter.lapsed_rule needs filter.lapsed=true."
_SINCE_UNTIL = "filter.since is after filter.until."
_NAME_DROP = "Name the namespaces to drop (drop_namespaces)."
_REVIEWED = "reviewed marks one run's Declared complete writes; send run and no drop_namespaces."
_CONFIRM = "Confirm with the preview_sha256 of a dry run."
_PERSON = "A person entry cannot be declassified."


class DeclassifyItem(BaseModel):
    """One row to declassify."""

    kind: ItemKind = Field(..., description="The row's kind.")
    id: str = Field(
        ...,
        min_length=1,
        max_length=1024,
        description=(
            "The row's id, as the labelled lists name it: a memory's memory_id, a "
            "document's address hash (the SHA-256 of its source_uri, hex) or a "
            "working-memory block's hash of its key."
        ),
    )


class DeclassifyFilter(BaseModel):
    """The rows of the target a declassification selects by their fields; every field set
    must match."""

    tags: list[Tag] = Field(
        default_factory=list, max_length=TAGS_MAX, description="Rows carrying every tag."
    )
    source_class: str | None = Field(
        default=None, max_length=64, description="Rows of this source class."
    )
    writer: str | None = Field(
        default=None, max_length=320, description="Rows this principal wrote (their actor)."
    )
    run: RunId | None = Field(
        default=None, description="Rows the run wrote; '' for rows written in no run."
    )
    since: datetime | None = Field(default=None, description="Rows written at or after it.")
    until: datetime | None = Field(default=None, description="Rows written before it.")
    lapsed: bool = Field(default=False, description="Rows carrying a removal that no longer holds.")
    lapsed_rule: RemovalRule | None = Field(
        default=None, description="With lapsed: only removals of this rule."
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.lapsed_rule is not None and not self.lapsed:
            raise ValueError(_LAPSED_RULE)
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError(_SINCE_UNTIL)
        return self


class GovernanceDeclassifyInput(PerItemInput, AudienceInput):
    """Remove namespaces from the labels and removals of a target's rows, selected by item,
    by the run that wrote them, or by a filter. The call is a dry run unless `dry_run` is
    false: it answers the count, the titles the caller reads, the other rows grouped by how
    many of their label namespaces the caller cannot read, and `preview_sha256`, which a
    confirm sends back. A row whose label empties moves to the target. Needs the declassify
    role of each namespace dropped; a person's decision, not served on MCP."""

    org: str = Field(..., description="The org.")
    namespace: NamespaceName = Field(..., description="The target the rows belong to.")
    items: list[DeclassifyItem] = Field(
        default_factory=list, max_length=ITEMS_MAX, description="The rows, by id."
    )
    run: RunId | None = Field(
        default=None, description="The rows this run wrote; '' for rows written in no run."
    )
    filter: DeclassifyFilter | None = Field(default=None, description="The rows that match.")
    # The call's ledger row is filed under the target, whose admin may read none of
    # these, so the row and its digest keep nothing of them.
    drop_namespaces: Annotated[list[NamespaceName], LEDGER_HIDDEN] = Field(
        default_factory=list,
        max_length=DROP_MAX,
        description=(
            "The namespaces to remove; empty only with filter.lapsed, which then drops the "
            "lapsed namespaces whose declassify role you hold."
        ),
    )
    reason: str = Field(default="", max_length=500, description="Why, for the audit row.")
    reviewed: bool = Field(
        default=False,
        description=(
            "With run alone: mark the target's Declared complete writes of that run ('' for "
            "those written in no run) reviewed, which rewrites nothing."
        ),
    )
    dry_run: bool = Field(
        default=True, description="Answer what the call would do; true by default."
    )
    preview_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="The dry run's preview_sha256, to confirm.",
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.reviewed and (self.items or self.filter is not None or self.drop_namespaces):
            raise ValueError(_REVIEWED)
        if self.reviewed and self.run is None:
            raise ValueError(_REVIEWED)
        if sum((bool(self.items), self.run is not None, self.filter is not None)) != 1:
            raise ValueError(_ONE_SELECTOR)
        lapsed = self.filter is not None and self.filter.lapsed
        if not self.drop_namespaces and not lapsed and not self.reviewed:
            raise ValueError(_NAME_DROP)
        if any(n.startswith(PERSON_ENTRY_PREFIX) for n in self.drop_namespaces):
            raise ValueError(_PERSON)
        if not self.dry_run and self.preview_sha256 is None:
            raise ValueError(_CONFIRM)
        return self


class DeclassifyTitle(BaseModel):
    kind: ItemKind = Field(..., description="The row's kind.")
    id: str = Field(..., description="The row's id, as `items` takes it.")
    title: Annotated[str, CONTENT] = Field(..., description="The row's title.")


class UnreadableGroup(BaseModel):
    unreadable_namespaces: int = Field(
        ..., ge=1, description="Label namespaces of each row you do not read."
    )
    rows: int = Field(..., ge=1, description="The rows.")


class GovernanceDeclassifyOutput(AudienceEcho):
    dry_run: bool = Field(..., description="True when nothing was changed.")
    count: int = Field(..., description="The rows selected.")
    titles: list[DeclassifyTitle] = Field(
        default_factory=list,
        description="The selected rows you read whole, at most 50.",
    )
    titles_truncated: bool = Field(default=False, description="More readable rows than titles.")
    unreadable: list[UnreadableGroup] = Field(
        default_factory=list,
        description="The other rows, by how many of their label namespaces you do not read.",
    )
    dropped_namespaces: list[str] = Field(
        default_factory=list, description="The namespaces removed, sorted."
    )
    preview_sha256: str = Field(..., description="Send it back with dry_run false to confirm.")
    declassified: int = Field(
        default=0,
        description=(
            "A confirm's rows rewritten. A row that changed after the confirm's selection "
            "was read is left as it was and not counted: run the dry run again for it."
        ),
    )
    moved_to_target: int = Field(
        default=0, description="A confirm's rows whose label emptied, now rows of the target."
    )


class LapsedEntry(BaseModel):
    namespace: str = Field(..., description="The namespace the removal named.")
    reason: LapseReason = Field(..., description="Why the removal no longer holds.")


class LabelView(BaseModel):
    """A labelled row's label, to a reader the row is served to: who else it is hidden
    from."""

    namespaces: list[str] = Field(
        default_factory=list,
        description="The label's namespaces: a reader must read each one to be served the row.",
    )
    person_only: bool = Field(
        default=False, description="The label holds a person's entry: the row is that person's."
    )
    lapsed: list[LapsedEntry] = Field(
        default_factory=list,
        description="Removals that no longer hold, of namespaces you read: the row is hidden "
        "from readers without them.",
    )
    can_disclose: bool = Field(
        default=False,
        description="You may publish this row's restricted items to the readers of "
        "`disclosure_target` from the dashboard: you hold the declassify role on each item's "
        "collection, every item's list admits you, its sources allow disclosure and you "
        "write the target.",
    )
    disclosure_target: str | None = Field(
        default=None,
        description="The namespace this row is published to, set exactly when "
        "`can_disclose` is true: where the row is written, never one a call picks.",
    )
    can_share: bool = Field(
        default=False,
        description="This row is kept for you and you may share it with the readers of its "
        "target whom its items' lists admit: `memory.update_by_id` with "
        "`per_item_outcome: labelled` shares it.",
    )
    can_request_publication: bool = Field(
        default=False,
        description="This row is kept for you and you cannot publish it yourself: you may ask "
        "the people who could to publish it to a target from the dashboard.",
    )


LabelledView = Literal[
    "namespaces",
    "rows",
    "removal_lapsed",
    "target_counts",
    "declared_complete",
    "external_content",
    "disclosures",
    "requests",
]


class GovernanceLabelledListInput(ReplyResume, PerItemInput, AudienceInput):
    """The labelled outputs a caller reviews: the label namespaces whose declassify role it
    holds and the targets it answers for (`namespaces`), a label namespace's labelled rows
    (`rows`) and rows whose removal lapsed (`removal_lapsed`), and of one target the counts
    of rows the caller does not read (`target_counts`), its Declared complete writes
    (`declared_complete`), its writes of external content (`external_content`) and the
    disclosures published to it (`disclosures`); and, in every namespace, the open
    publication requests naming the caller (`requests`). A person's review, not served on
    MCP."""

    org: str = Field(..., description="The org.")
    namespace: NamespaceName = Field(
        ...,
        description=(
            "rows, removal_lapsed: the label namespace; namespaces, requests: the page's "
            "namespace; the others: the target."
        ),
    )
    view: LabelledView = Field(..., description="What to list.")
    writer: str | None = Field(
        default=None, max_length=320, description="external_content: one writer's rows."
    )
    day: date | None = Field(default=None, description="external_content: one day's rows.")
    since: datetime | None = Field(
        default=None,
        description="Writes at or after it: 30 days back by default, at most 90.",
    )
    limit: int = Field(default=50, ge=1, le=LIST_LIMIT_MAX, description="Rows per page.")
    cursor: str | None = Field(
        default=None, max_length=CURSOR_MAX_CHARS, description="next_cursor of the previous page."
    )

    @model_validator(mode="after")
    def _drill_down(self) -> Self:
        if (self.writer is None) != (self.day is None):
            raise ValueError("external_content's drill-down takes writer and day together.")
        return self


class DerivedItem(BaseModel):
    kind: Literal["memory", "knowledge"] = Field(..., description="The cited item's kind.")
    namespace: str = Field(..., description="Its namespace.")
    id: str = Field(..., description="Its memory key, or its source_uri.")
    title: Annotated[str, CONTENT] = Field(..., description="Its title.")


class LabelledRow(BaseModel):
    kind: ItemKind = Field(..., description="The row's kind.")
    id: str = Field(
        ...,
        description="The row's id, as declassify's items take it; it never names its content.",
    )
    target: str = Field(..., description="The target the row belongs to.")
    title: Annotated[str | None, CONTENT] = Field(
        default=None,
        description=(
            "The row's title; null unless your label scope of its target admits the row, its "
            "removals included, and, for a document, a read serves its address."
        ),
    )
    label_namespaces: list[str] = Field(
        default_factory=list, description="The label namespaces you read."
    )
    unreadable_namespaces: int = Field(default=0, description="Label namespaces you do not read.")
    lapsed: list[LapsedEntry] = Field(
        default_factory=list, description="Its removals that no longer hold."
    )
    run: str = Field(default="", description="The run that wrote it; '' for none.")
    writer: str = Field(default="", description="Who wrote it.")
    written_at: datetime = Field(..., description="When it was written.")
    derived_from: list[DerivedItem] = Field(
        default_factory=list, description="The items its write cited that you read."
    )
    derived_from_unreadable: int = Field(
        default=0,
        description=(
            "The other cited items its write's audit row keeps, which hold no document the "
            "write's own read did not find: unreadable to you, deleted or never stored."
        ),
    )


class LabelledCount(BaseModel):
    target: str = Field(..., description="The target.")
    unreadable_rows: int = Field(
        ..., description="Its labelled rows whose label names a namespace you do not read."
    )
    lapsed_rows: int = Field(
        ..., description="Its rows carrying a lapsed removal of a namespace you do not read."
    )


class DeclaredRow(BaseModel):
    kind: ItemKind = Field(..., description="The row's kind.")
    id: str = Field(
        ...,
        description="The row's id, as declassify's items take it; it never names its content.",
    )
    title: Annotated[str | None, CONTENT] = Field(
        default=None, description="Its title, when you read the row."
    )
    writer: str = Field(..., description="Who wrote it.")
    written_at: datetime = Field(..., description="When.")
    run: str = Field(default="", description="The run it was written in.")
    excluded_namespaces: list[str] = Field(
        default_factory=list,
        description="Namespaces its runs read that its label leaves out, of those you read.",
    )
    excluded_unreadable: int = Field(default=0, description="The others, which you do not read.")
    declassifiable: list[str] = Field(
        default_factory=list,
        description="Its label's namespaces whose declassify role you hold: what Declassify drops.",
    )


class DisclosedItem(BaseModel):
    id: str = Field(..., description="The item, as `derived_from` names it.")
    title: Annotated[str, CONTENT] = Field(default="", description="Its document's title.")


class DisclosedSource(BaseModel):
    source: str = Field(
        ...,
        description="The source the items came from; '' for items whose source cannot be "
        "named: erased, no longer served, from a source no longer registered, or unread "
        "(`degraded`).",
    )
    count: int = Field(..., description="How many of the disclosure's items came from it.")


class DisclosureRow(BaseModel):
    memory_id: str = Field(..., description="The row the target's readers now read.")
    from_memory_id: str = Field(
        default="", description="The kept or labelled row it was published from; '' for a write."
    )
    op: str = Field(..., description="The op that published it.")
    person: str = Field(..., description="The person who published it.")
    disclosed_at: datetime = Field(..., description="When.")
    item_count: int = Field(..., description="How many restricted items it published.")
    items: list[DisclosedItem] | None = Field(
        default=None,
        description="Each item with its title, only when every item's list admits you; else "
        "null, and `sources` counts them.",
    )
    sources: list[DisclosedSource] = Field(
        default_factory=list,
        description="When `items` is null: the items' sources by name, each with a count.",
    )


class PublicationRequestRow(BaseModel):
    request_id: str = Field(..., description="The request, as memory.publish_decline takes it.")
    memory_id: str = Field(..., description="The kept row asked to be published.")
    title: Annotated[str, CONTENT] = Field(..., description="The row's key.")
    target: str = Field(..., description="Where its person asks it to be published.")
    requester: str = Field(..., description="The row's person, who asked.")
    opened_at: datetime = Field(..., description="When.")
    items: list[str] = Field(
        default_factory=list,
        description="The restricted items it draws on, as derived_from names them.",
    )
    keeps: list[str] = Field(
        default_factory=list,
        description="The namespaces its label also names, which publishing keeps.",
    )


class ExternalCount(BaseModel):
    writer: str = Field(..., description="The writer.")
    day: date = Field(..., description="The day (UTC).")
    writes: int = Field(..., description="Its writes of external content that day.")


class LabelledNamespace(BaseModel):
    namespace: str = Field(..., description="The namespace.")
    # declassify: a label namespace whose declassify role the caller holds (Rows, Removal
    # lapsed); target_admin / target_declassify: a target listed for its labelled or
    # declared writes, which the caller administers / whose declassify role it holds.
    role: Literal["declassify", "target_admin", "target_declassify"] = Field(
        ..., description="Why it is listed to you."
    )
    pending: int | None = Field(
        default=None,
        description=(
            "What waits for your review there: a label namespace's runs of labelled rows, a "
            "target's runs of Declared complete writes; null where none can wait."
        ),
    )


class GovernanceLabelledListOutput(AudienceEcho):
    view: LabelledView = Field(..., description="The view answered.")
    namespaces: list[LabelledNamespace] = Field(default_factory=list, description="namespaces.")
    rows: list[LabelledRow] = Field(default_factory=list, description="rows, removal_lapsed.")
    counts: list[LabelledCount] = Field(default_factory=list, description="target_counts.")
    declared: list[DeclaredRow] = Field(
        default_factory=list,
        description="declared_complete, and external_content's drill-down.",
    )
    external: list[ExternalCount] = Field(default_factory=list, description="external_content.")
    disclosures: list[DisclosureRow] = Field(default_factory=list, description="disclosures.")
    requests: list[PublicationRequestRow] = Field(
        default_factory=list,
        description="requests: the open requests naming you, newest first, each one you can "
        "still publish.",
    )
    next_cursor: str | None = Field(default=None, description="Send as cursor for the next page.")


__all__ = [
    "DeclaredRow",
    "DeclassifyFilter",
    "DeclassifyItem",
    "DeclassifyTitle",
    "DerivedItem",
    "DisclosedItem",
    "DisclosedSource",
    "DisclosureRow",
    "ExternalCount",
    "GovernanceDeclassifyInput",
    "GovernanceDeclassifyOutput",
    "GovernanceLabelledListInput",
    "GovernanceLabelledListOutput",
    "LabelView",
    "LabelledCount",
    "LabelledNamespace",
    "LabelledRow",
    "LabelledView",
    "LapsedEntry",
    "PublicationRequestRow",
    "UnreadableGroup",
]

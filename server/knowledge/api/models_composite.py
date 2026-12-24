"""A namespace's composite reads: a named set of searches, fetches, queries and live
operations with parameters and bindings, which a namespace admin declares, a person
approves by digest, and the catalogue then lists as a card."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, model_validator

from server.core.errors import ValidationError
from server.core.hashing import canonical_json
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import Envelope
from server.knowledge.domain import composites as dom
from server.knowledge.domain.catalog_card import DESCRIPTION_MAX
from server.operations.reply_shape import ReplyResume
from server.settings.catalog import COMPOSITE_PARTS_CEILING

CompositeName = Annotated[str, Field(min_length=2, max_length=64, pattern=dom.NAME_PATTERN)]
PartId = Annotated[str, Field(min_length=1, max_length=32, pattern=dom.PART_ID_PATTERN)]
ParamName = Annotated[str, Field(min_length=1, max_length=32, pattern=dom.PARAM_PATTERN)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_ParamText = Annotated[str, Field(max_length=dom.STRING_PARAM_MAX)]
ParamValue = (
    StrictBool
    | StrictInt
    | StrictFloat
    | _ParamText
    | Annotated[list[_ParamText], Field(max_length=dom.STRINGS_PARAM_MAX, fail_fast=True)]
)
CompositeState = Literal["pending", "approved", "superseded", "removed"]


class ParamIn(ClosedModel):
    # The parameter's name, as a call's `params` names it.
    name: ParamName
    # string, integer, number, boolean or strings (a list of strings).
    type: dom.ParamType
    # Whether a call must send it.
    required: bool = False
    # The value a call that leaves it out runs with; of the parameter's type.
    default: ParamValue | None = None
    # What the parameter means, shown on the card.
    description: str = Field(default="", max_length=dom.PARAM_DESCRIPTION_MAX)

    @model_validator(mode="after")
    def _default_fits(self) -> Self:
        if self.default is not None and not dom.default_fits(self.type, self.default):
            raise ValueError(f"default is not a value of type {self.type}")
        return self


class BindingIn(ClosedModel):
    # The request field the binding fills, dotted; `name[]` maps a list into objects:
    # `items[].source_uri`.
    path: str = Field(min_length=1, max_length=128, pattern=dom.PATH_PATTERN)
    # The parameter whose value it takes; send this or `part`.
    param: ParamName | None = None
    # An earlier part whose answer it takes, with `select`.
    part: PartId | None = None
    # What it takes of the part's answer: `addresses` of a search's or a fetch's items, or
    # `column:<name>` of a query's or a live operation's rows.
    select: str | None = Field(default=None, max_length=72, pattern=dom.SELECT_PATTERN)

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.param is None) == (self.part is None):
            raise ValueError("send exactly one of param and part")
        if self.param is not None and self.select is not None:
            raise ValueError("select goes only with part")
        if self.part is not None and self.select is None:
            raise ValueError("a part binding names what it selects")
        return self


class PartIn(ClosedModel):
    # The part's id, unique in the composite.
    id: PartId
    # search (search.query), fetch (knowledge.get), query (knowledge.query) or live (one
    # named operation of live.query).
    kind: dom.PartKind
    # The op's request, less the fields each call supplies (org, agent, user_id,
    # session_id, read_scope, audience, run_id, deadline_ms, reply_chars,
    # include_per_item).
    request: dict[str, Any] = Field(default_factory=dict)
    # The request fields filled at run from a parameter or an earlier part.
    bindings: list[BindingIn] = Field(
        default_factory=list, max_length=dom.BINDINGS_MAX, fail_fast=True
    )


class CompositeSetInput(BaseModel):
    """Declare a composite read of the namespace, or check one with `dry_run`. Each part's
    request is checked against its op's input; a declaration stored is pending until a
    person approves its digest."""

    org: str
    namespace: str
    # The composite's name: one path segment, called as `<namespace>/composite/<name>`.
    name: CompositeName
    # What it answers, as its catalogue card shows it.
    description: str = Field(min_length=1, max_length=DESCRIPTION_MAX)
    # The parameters a call sends.
    params: list[ParamIn] = Field(default_factory=list, max_length=dom.PARAMS_MAX, fail_fast=True)
    # The reads, in order; at most knowledge_composite_max_parts.
    parts: list[PartIn] = Field(min_length=1, max_length=COMPOSITE_PARTS_CEILING, fail_fast=True)
    # Check each part and answer its errors, storing nothing; default false.
    dry_run: bool = False

    @model_validator(mode="after")
    def _requests_fit(self) -> Self:
        for part in self.parts:
            if len(canonical_json(part.request)) > dom.REQUEST_CHARS_MAX:
                raise ValidationError(
                    f"Part {part.id}'s request is longer than {dom.REQUEST_CHARS_MAX} "
                    "characters as JSON.",
                    reason="invalid_part",
                    part=part.id,
                    field="request",
                )
        return self


class FieldError(BaseModel):
    # Where the part's request is refused: `request.top_k`, or a live part's
    # `request.params.days`; `kind` when this server does not serve the part's op. It
    # stops at the parent of a key whose name an answer cannot repeat, such as an empty one.
    loc: str
    # Why, never the value sent: the input model's words, `<op> has no such field` for a
    # key the op would drop, or `<op> is not served by this server` at `kind`. The input
    # model's words end with " (at a key whose name is not shown)" when the error's own
    # place runs through such a key and `loc` stops at its parent. Keys the op has no
    # field for that cannot all be listed are one error at `request`, whose `msg` says
    # their names are not shown.
    msg: str


class PartCheck(BaseModel):
    id: str
    kind: dom.PartKind
    # The op the part runs.
    op: str
    valid: bool
    errors: list[FieldError] = Field(default_factory=list)


class LintView(BaseModel):
    """A finding of the card lint on a text the card shows."""

    rule: str
    # refuse (approval refuses the version) or advise.
    action: Literal["refuse", "advise"]
    # The text: `description`, `params.<i>.description`, or `params.<i>.default` (of a
    # `strings` default, `params.<i>.default.<j>`).
    field: str
    # The matched word, phrase or host; never the whole text.
    detail: str


class CompositeSetOutput(BaseModel):
    name: str
    # The version's digest: its description and declaration, without the name.
    digest: str
    # pending or approved for a stored version; null on a dry run.
    state: CompositeState | None
    # Whether this call wrote it: false on a dry run and when the digest was already
    # pending or approved.
    stored: bool
    # Each part's check against its op's input.
    parts: list[PartCheck]
    # The part ids by dependency depth: a wave runs once the waves before it answered.
    waves: list[list[str]]
    # The card lint's findings on the texts the card shows: the description, and each
    # parameter's description and default; approval refuses a refusing one.
    lint: list[LintView]


class CompositeApproveInput(BaseModel):
    """Approve a pending composite read by its digest: it serves to every reader of the
    namespace and its catalogue card is published. Only a person approves, over HTTP."""

    org: str
    namespace: str
    name: CompositeName
    # The digest knowledge.composite.set answered.
    digest: Digest


class CompositeApproveOutput(BaseModel):
    name: str
    digest: str
    state: Literal["approved"]
    # False when this digest was already approved.
    changed: bool
    # The digest that served before; null when none did.
    superseded: str | None = None


class CompositeListInput(ReplyResume):
    """List the namespace's approved composite reads with their parameters and parts.

    A namespace admin's answer also carries each part's request and bindings, the lint and
    `set_at`, and `include_pending` adds the pending versions."""

    org: str
    namespace: str
    # One composite's versions only.
    name: CompositeName | None = None
    # Pending versions too, to a namespace admin; another caller is answered approved ones
    # alone, and `applied` names the field.
    include_pending: bool = False


class ParamView(BaseModel):
    name: str
    type: dom.ParamType
    required: bool
    default: Any = None
    description: str = ""


class PartSummary(BaseModel):
    id: str
    kind: dom.PartKind


class PartDetail(PartSummary):
    """A part as a namespace admin is shown it."""

    # The op it runs; a live part's op is its request's <namespace>/<source>/<operation>.
    op: str
    # The namespace it reads: its request's, else the composite's.
    namespace: str
    request: dict[str, Any]
    bindings: list[dict[str, str]]


class CompositeEntry(BaseModel):
    name: str
    digest: str
    state: CompositeState
    # As written, to a namespace admin; to another reader as the card serves it, empty
    # while the card lint refuses it.
    description: str
    # As the description: to another reader, a parameter's description empty and its
    # default null while the card lint refuses it.
    params: list[ParamView]
    parts: list[PartDetail | PartSummary]
    waves: list[list[str]]
    # A call of it: {"op": "<namespace>/composite/<name>", "params": {...}}.
    example: dict[str, Any]
    approved_at: datetime | None = None
    # When it was set; to a namespace admin.
    set_at: datetime | None = None
    # The card lint's findings on the texts the card shows; to a namespace admin.
    lint: list[LintView] | None = None


class CompositeListOutput(Envelope):
    composites: list[CompositeEntry] = Field(default_factory=list)


class CompositeRemoveInput(BaseModel):
    """Discard a pending version of a composite read by its digest, which leaves the
    approved one serving; or, without a digest, retire the name and its card."""

    org: str
    namespace: str
    name: CompositeName
    # A pending version to discard; left out, the name and its card are retired.
    digest: Digest | None = None


class CompositeRemoveOutput(BaseModel):
    name: str
    # The digests set to removed.
    removed: list[str]

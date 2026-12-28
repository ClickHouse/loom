"""memory.demonstrate — the nearest labelled examples, a vote, and a few-shot
block. Examples are ordinary memories tagged
`<example_tag>` plus `<label_prefix><label>`; nothing new is stored."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.reply_shape import ReplyChars


class MemoryDemonstrateInput(ReplyChars, PerItemInput, AudienceInput):
    org: str
    namespace: str
    agent: str = "*"
    # The input to classify; the example memories nearest to it are retrieved.
    query: str = Field(min_length=1, max_length=4000)
    # At most this many labelled examples feed the vote and the block, 1-50.
    k: int = Field(default=8, ge=1, le=50)
    # Only memories carrying this tag are examples.
    example_tag: str = Field(default="example", min_length=1, max_length=64)
    # The label rides as a second tag: "<label_prefix><label>".
    label_prefix: str = Field(default="label:", min_length=1, max_length=32)
    # `this` searches `namespace`; `all_mine` also the caller's own namespaces (up to the
    # fan-out cap), but labels are read from `namespace` only.
    namespace_scope: Literal["this", "all_mine"] = "this"
    # Below this normalised top-vote margin the prediction is reported but
    # `abstain` is set, so a caller can fall back to its own reasoning.
    min_margin: float = Field(default=0.0, ge=0.0, le=1.0)
    # Character budget of `few_shot_block`; the nearest example is always included.
    max_block_chars: int = Field(default=6000, ge=200, le=60000)
    # A page an earlier answer's `cut.next` names: the examples a reply budget left out of
    # it, each read again by key under the caller's access now, with no search. A page
    # serves its examples and their block alone: the vote is the first answer's. Empty
    # searches. An unknown or expired page answers no examples, abstaining with
    # `page_expired`.
    page: str = Field(default="", max_length=120, json_schema_extra=MCP_HIDDEN)


class DemonstrationRow(BaseModel):
    memory_key: str
    text: str
    label: Annotated[str, CONTENT]
    similarity: float
    # `imported` or `external` when the example's memory was copied from outside Loom (a
    # memory whose class is unknown counts as `imported`); '' for any other. Over MCP its
    # text and label are fenced as data.
    source_class: str = ""


class MemoryDemonstrateOutput(AudienceEcho):
    # The query, echoed.
    query: str
    # The labelled examples used, nearest first, at most `k`.
    demonstrations: list[DemonstrationRow]
    # label -> normalised similarity-weighted vote (sums to 1 when any); empty on a page,
    # whose examples were counted in the first answer's vote.
    votes: Annotated[dict[str, float], CONTENT] = Field(default_factory=dict)
    # The label with the largest vote; "" when no labelled example was found, and on a page.
    predicted_label: Annotated[str, CONTENT] = ""
    # The top vote minus the runner-up (votes sum to 1); 1.0 when only one label voted.
    margin: float = 0.0
    # True when no labelled example was found, `margin` is below `min_margin` (the
    # prediction is still returned), or a `page` is no longer available.
    abstain: bool = False
    # `no_examples`, `no_labelled_examples` or `low_margin`; on a page, `page_expired`
    # when the page is unknown, not yet stored or expired: call again without `page`. ""
    # when not abstaining.
    abstain_reason: str = ""
    # The examples as `Input:` / `Label:` pairs for a prompt, nearest first, within
    # `max_block_chars`; absent from a reply a reply budget cut, since it would show the
    # examples the cut left out. On every transport a copied example's pair is fenced as
    # data, and a block that fences one opens with the sentence that says what the markers
    # mean.
    few_shot_block: Annotated[str, CONTENT] = ""
    # The strictest copied class of the examples the vote counted, or a page serves:
    # `imported` over `external`; '' when none was copied from outside Loom. Over MCP the
    # vote and the predicted label of such an answer are fenced as data, and so is every
    # example's text and label.
    source_class: str = ""
    # How many nearest memories were examined and how many carried a label.
    examined: int = 0
    # How many of them carried a label (the demonstrations used, at most `k`).
    labelled: int = 0
    # The memory search hit each demonstration was read from, in the same order: a reply
    # budget's cut parks those of the demonstrations it leaves out
    # (`search_pages.hit_list_parker`).
    _hits: list[Any] = PrivateAttr(default_factory=list)
    # On a page, the notes the page carried from the answer its hits were ranked in, which
    # a cut of the page parks again in place of the request's own; None for a first answer.
    _page_notes: list[str] | None = PrivateAttr(default=None)

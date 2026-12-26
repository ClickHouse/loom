"""Wire models of `knowledge.suites.decision_sample` (handler in
server/knowledge/app/decision_strata.py, the rule and its sentence in
server/knowledge/domain/decision_strata.py)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from server.knowledge.domain.decision_strata import SEED_MAX, Origin


class SampleRuleIn(BaseModel):
    # The origins drawn, each by its own share; empty draws all five.
    origins: list[Origin] = Field(default_factory=list, max_length=5)
    # Mined decisions drawn per origin for the precision sample (0-500).
    precision_per_origin: int = Field(default=100, ge=0, le=500)
    # Documents drawn per origin for the labelling sample (0-200).
    documents_per_origin: int = Field(default=30, ge=0, le=200)
    # Whether each sampled document's set takes up to three documents linked to it.
    linked: bool = True
    # The item-time window, at most 366 days; unset, the 90 days before `until`.
    since: AwareDatetime | None = None
    # The window's end; unset, now.
    until: AwareDatetime | None = None
    # Source names of the namespace to draw from; empty draws every source that is not
    # rolling and either mines decisions or is mirrored. A rolling source is never drawn.
    sources: list[str] = Field(default_factory=list, max_length=32)
    # The seed of the draw's hash order (0 to 2^53 - 1); set it to repeat an earlier draw,
    # unset draws one.
    seed: int | None = Field(default=None, ge=0, le=SEED_MAX)


class DecisionSampleInput(BaseModel):
    """Draw, read or close a namespace's measurement task of mined decisions."""

    org: str
    namespace: str
    # `draw` a new task (refused while one is open), `get` a task, `close` it.
    action: Literal["draw", "get", "close"]
    # With `get` or `close`, the task; '' names the open task, else the newest closed one.
    task_id: str = Field(default="", max_length=64)
    # With `draw` only: the rule the task is drawn by; unset takes every default.
    rule: SampleRuleIn | None = None
    # With `get`: also list the sampled items your own read admits, a page at a time.
    include_items: bool = False
    # Items per page (1-100).
    limit: int = Field(default=50, ge=1, le=100)
    # The `next_cursor` of the page before.
    cursor: str = Field(default="", max_length=64)

    @model_validator(mode="after")
    def _fields_of_their_action(self) -> DecisionSampleInput:
        if self.rule is not None and self.action != "draw":
            raise ValueError("`rule` is sent with the `draw` action only")
        if self.task_id and self.action == "draw":
            raise ValueError("`task_id` is sent with `get` or `close` only; a draw makes one")
        return self


class OriginProgress(BaseModel):
    # Mined decisions drawn for the precision sample.
    precision_drawn: int = 0
    # Documents drawn for the labelling sample.
    documents_drawn: int = 0
    # Documents a link of a sampled document joined to its set.
    linked_drawn: int = 0
    # Items whose address holds no live document now.
    left: int = 0
    # How many fewer than the rule asked the draw found.
    short: int = 0


class SampledItemOut(BaseModel):
    # The item's id within its task.
    item_id: str
    # `precision`: a mined decision; `labelling`: a document.
    item_kind: Literal["precision", "labelling"]
    # Where the item's words were said.
    origin: Origin
    # The task's namespace, also for an item read through its own list.
    namespace: str
    # `namespace`: every admin of the namespace reads the item; `per_item`: only a reader
    # its own access list admits.
    access: Literal["namespace", "per_item"]
    # The document's address; for a decision, the address of the item it was first mined
    # from.
    source_uri: str
    # The document's revision live at the draw; for a decision, the one it was first
    # mined from.
    revision: int
    # The set the item is claimed with: a sampled document's item id for it and its
    # linked documents, else the item's own id.
    set_id: str
    # The mined decision's memory id; '' for a document.
    memory_id: str = ""
    # The mined decision's memory key; '' for a document.
    memory_key: str = ""


class DecisionSampleOutput(BaseModel):
    # '' with state `none`.
    task_id: str = ""
    # `none`: the namespace has no task.
    state: Literal["open", "closed", "none"]
    # The rule the task was drawn by, every default filled in.
    rule: SampleRuleIn | None = None
    # The rule as one sentence a person can check.
    rule_text: str = ""
    # When the task was drawn (UTC).
    drawn_at: datetime | None = None
    # Each drawn origin's progress.
    origins: dict[str, OriginProgress] = Field(default_factory=dict)
    # With `include_items`: the page's items your own read admits, by reference.
    items: list[SampledItemOut] = Field(default_factory=list)
    # The page's items your read does not admit.
    hidden_items: int = 0
    # Pass as `cursor` for the next page; '' on the last.
    next_cursor: str = ""

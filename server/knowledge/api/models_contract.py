"""Wire models of a source's contract (docs/architecture/source-contract.md): the rung, lag
bounds, terms and deletion action a namespace admin sets with `knowledge.source.update` and
`knowledge.source.worker_assign`, and the contract a worker's done commit declares
(`knowledge.source.worker.commit`). The view list, inspect and the catalogue answer is
`models_catalog.ContractView`, beside the card's other parts."""

from __future__ import annotations

import re
from typing import Annotated, Final

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from server.core.input_bounds import ClosedModel
from server.knowledge.domain.contract_choice import CACHE_TTL_MAX_S, CACHE_TTL_MIN_S, ContractChange
from server.knowledge.domain.modes import DeletionAction, Rung, RungName
from server.knowledge.domain.source_contract import (
    ClockName,
    CredentialMode,
    OutsideBodies,
    Storage,
    Terms,
)

LAG_BOUND_MIN_S: Final = 60  # not a setting: below a minute no clock is measured
# not a setting: one year; the deletion bound is further cut by
# `knowledge_source_deletion_lag_max_seconds`
LAG_BOUND_MAX_S: Final = 31_536_000
ROLLING_DAYS_MAX: Final = 3650  # not a setting: the wire's bound on a rolling window
MODES_MAX: Final = 16  # not a setting: a spec declares at most 16 data sets
# not a setting: the words one declared data set names, above the words any worker knows
# yet, so a word a later worker declares never fails its commit
DECLARED_WORDS_MAX: Final = 32
TERMS_NOTE_MAX: Final = 500  # not a setting: the wire's bound on the terms' note
_DATA_SET = re.compile(r"[a-z0-9_][a-z0-9_.-]{0,63}")


def _data_set(name: str) -> str:
    if not _DATA_SET.fullmatch(name):
        raise ValueError(
            "a data set name is 1-64 of a-z, 0-9, _, . and -, starting with a letter, digit or _"
        )
    return name


# The shape is checked after the bounds, not as a schema pattern: a pattern on a map's key
# turns the map's schema into pattern properties, which the SDKs' types do not take.
DataSetName = Annotated[
    str, StringConstraints(min_length=1, max_length=64), AfterValidator(_data_set)
]
# A capability word as a worker declares it. Any short word is taken and one this build
# does not know proves nothing, so a worker that knows a later word never has its commit
# refused here.
DeclaredWord = Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,32}$")]


class RungChoice(ClosedModel):
    """A rung of the mode ladder, the shape of a card's `RungView`, so a rung read from a
    card is sent back unchanged."""

    name: RungName = Field(
        ...,
        description="none, live, cache (with ttl_s), rolling (with days) or index; delegated "
        "is reserved and refused.",
    )
    days: int | None = Field(
        None, ge=1, le=ROLLING_DAYS_MAX, description="rolling only: the window in days."
    )
    ttl_s: int | None = Field(
        None,
        ge=CACHE_TTL_MIN_S,
        le=CACHE_TTL_MAX_S,
        description="cache only: how long a result is kept, in seconds.",
    )

    @model_validator(mode="after")
    def _shape(self) -> RungChoice:
        # A null counts as not sent, so a RungView's dump validates as it is.
        if self.name == "rolling" and self.days is None:
            raise ValueError("rolling takes days")
        if self.name == "cache" and self.ttl_s is None:
            raise ValueError("cache takes ttl_s")
        if self.days is not None and self.name != "rolling":
            raise ValueError("only rolling takes days")
        if self.ttl_s is not None and self.name != "cache":
            raise ValueError("only cache takes ttl_s")
        return self

    def rung(self) -> Rung:
        return Rung(self.name, days=self.days, ttl_s=self.ttl_s)


_LagBound = Annotated[int, Field(ge=LAG_BOUND_MIN_S, le=LAG_BOUND_MAX_S)]


class LagBoundsInput(ClosedModel):
    """How far, in seconds, each clock of a source may lag before its state changes; a
    null clock is not changed."""

    content_s: _LagBound | None = Field(default=None, description="The content clock's bound.")
    permissions_s: _LagBound | None = Field(
        default=None, description="The permissions clock's bound."
    )
    discoverability_s: _LagBound | None = Field(
        default=None, description="The discoverability clock's bound."
    )
    deletion_s: _LagBound | None = Field(default=None, description="The deletion clock's bound.")

    def sent(self) -> dict[ClockName, int]:
        """{clock: seconds} of each clock given."""
        given: dict[ClockName, int | None] = {
            "content": self.content_s,
            "permissions": self.permissions_s,
            "discoverability": self.discoverability_s,
            "deletion": self.deletion_s,
        }
        return {clock: s for clock, s in given.items() if s is not None}


class TermsInput(ClosedModel):
    """What the upstream's terms let Loom keep: copies with no bound, copies for
    `bounded_days`, or none."""

    storage: Storage = Field(..., description="allowed, bounded or forbidden.")
    bounded_days: int | None = Field(
        None, ge=1, le=ROLLING_DAYS_MAX, description="bounded only: the days a copy is kept."
    )
    note: str = Field("", max_length=TERMS_NOTE_MAX, description="Why, in a sentence; optional.")
    outside_bodies: OutsideBodies | None = Field(
        None,
        description="Whether the terms let a mail source store the bodies of messages from "
        "senders outside the org's verified domains: allow or deny; null when they do not "
        "say, which stores none. An admin's terms that leave it out keep the spec's, and "
        "allow where the spec does not say allow is refused terms_looser. A change reaches "
        "a stored thread when the thread is next written, as a sender field's does. Sent "
        "only once every live process reads it (503 OVERLOADED `rollout_incomplete`); a "
        "worker sends it in a declared contract only while its claim lists `mail_terms`.",
    )

    @model_validator(mode="after")
    def _shape(self) -> TermsInput:
        if (self.storage == "bounded") != (self.bounded_days is not None):
            raise ValueError("bounded takes bounded_days, and only bounded does")
        return self

    def terms(self) -> Terms:
        return Terms(
            self.storage,
            bounded_days=self.bounded_days or 0,
            note=self.note,
            outside_bodies=self.outside_bodies,
        )


# The contract fields of `knowledge.source.update` and `.worker_assign`: None changes nothing.
ModesField = Annotated[
    dict[DataSetName, RungChoice | None] | None,
    Field(
        max_length=MODES_MAX,
        fail_fast=True,
        description="Namespace admins only: the rung each named data set is read at, at most "
        "the rung its proven words and its terms allow; null for a data set removes its "
        "choice, and null for the field keeps every choice.",
    ),
]
LagBoundsField = Annotated[
    LagBoundsInput | None,
    Field(
        description="Namespace admins only: each clock's lag bound in seconds, at most the "
        "spec's; null keeps them.",
    ),
]
TermsField = Annotated[
    TermsInput | None,
    Field(
        description="Namespace admins only: the terms Loom keeps copies under, at most the "
        "spec's; null keeps them.",
    ),
]

DeletionLagActionField = Annotated[
    DeletionAction | None,
    Field(
        description="Namespace admins only: what reads do once the source's deletion clock "
        "is past its bound. flag (the default) shows the clock behind. withhold leaves the "
        "source's documents out of every read, and searches of its namespace scan instead "
        "of reading the vector index, which costs more CPU for each search. A mirrored "
        "source or a worker copy always withholds, so flag is refused for it. Null keeps "
        "the stored action.",
    ),
]


def change_of(
    modes: dict[str, RungChoice | None] | None,
    lag_bounds: LagBoundsInput | None,
    terms: TermsInput | None,
    deletion_lag_action: DeletionAction | None = None,
) -> ContractChange:
    """The change the contract fields of one call send."""
    return ContractChange(
        modes=None
        if modes is None
        else {name: choice.rung() if choice else None for name, choice in modes.items()},
        lag_bounds=None if lag_bounds is None else lag_bounds.sent(),
        terms=None if terms is None else terms.terms(),
        deletion_lag_action=deletion_lag_action,
    )


class DeclaredDataSet(ClosedModel):
    """One data set a worker's spec declares, and the capability words its reader claims
    for it; [] for every word the spec claims."""

    name: DataSetName = Field(..., description="The data set's name.")
    words: list[DeclaredWord] = Field(
        default_factory=list, max_length=DECLARED_WORDS_MAX, description="The words claimed for it."
    )


class DeclaredContract(ClosedModel):
    """The contract a worker's spec declares in its `conformance` block, which the spec's
    digest covers: its data sets, its lag bounds, its terms and its credential mode."""

    data_sets: list[DeclaredDataSet] = Field(
        default_factory=list,
        max_length=MODES_MAX,
        description="The spec's data sets; [] for one, `documents`.",
    )
    lag_bounds: LagBoundsInput = Field(
        default_factory=LagBoundsInput, description="The spec's lag bound of each clock."
    )
    terms: TermsInput | None = Field(None, description="The upstream's terms; null for allowed.")
    credential_mode: CredentialMode = Field(
        "service", description="service, connected, obo or none."
    )

    @model_validator(mode="after")
    def _names_once(self) -> DeclaredContract:
        if len({d.name for d in self.data_sets}) != len(self.data_sets):
            raise ValueError("a data set is declared once")
        return self


DeclaredContractField = Annotated[
    DeclaredContract | None,
    Field(
        description="With `done`, from a worker whose claim answer lists `contract_declared`: "
        "the contract the bound spec declares, stored for the assigned profile's digest.",
    ),
]

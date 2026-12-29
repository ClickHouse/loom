"""The capability words a reader's spec may claim and the `conformance` block that claims
them. The words are the server's (`server.knowledge.domain.source_contract.WORDS`), in the
same order; an integration test holds the two equal, since the worker imports no server
code. The block's `contract` declares the spec's data sets, lag bounds, terms and
credential mode, which a done commit sends to a server that stores them; its bounds are
the server's commit model's (`server.knowledge.api.models_contract.DeclaredContract`),
which a unit test holds, so a contract the spec takes is never one the server refuses."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Word = Literal[
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
    "identities",
    "service_auth",
    "live_ops",
    "relations",
    "facets",
    "person_listing",
]
WORDS: Final[tuple[Word, ...]] = get_args(Word)

_Scope = Annotated[str, StringConstraints(min_length=1, max_length=128)]
_CLOSED = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
LAG_BOUND_MIN_S: Final = 60
LAG_BOUND_MAX_S: Final = 31_536_000
ROLLING_DAYS_MAX: Final = 3650
DATA_SETS_MAX: Final = 16
TERMS_NOTE_MAX: Final = 500
_Bound = Annotated[int, Field(ge=LAG_BOUND_MIN_S, le=LAG_BOUND_MAX_S)]


class LagBounds(BaseModel):
    """How far, in seconds, each clock may lag before its state changes; none for the
    deployment's bound."""

    model_config = _CLOSED

    content_s: _Bound | None = None
    permissions_s: _Bound | None = None
    discoverability_s: _Bound | None = None
    deletion_s: _Bound | None = None


class Terms(BaseModel):
    """What the upstream's terms let Loom keep: copies with no bound, copies for
    `bounded_days`, or none; and whether a mail source may store the bodies of messages
    from senders outside the org's verified domains (`outside_bodies`), left out when the
    terms do not say, which stores none. The turn sends `outside_bodies` only to a server
    that lists `mail_terms`."""

    model_config = _CLOSED

    storage: Literal["allowed", "bounded", "forbidden"]
    bounded_days: Annotated[int, Field(ge=1, le=ROLLING_DAYS_MAX)] | None = None
    note: str = Field("", max_length=TERMS_NOTE_MAX)
    outside_bodies: Literal["allow", "deny"] | None = None

    @model_validator(mode="after")
    def _shape(self) -> Terms:
        if (self.storage == "bounded") != (self.bounded_days is not None):
            raise ValueError("bounded takes bounded_days, and only bounded does")
        return self


class DataSet(BaseModel):
    """One collection the spec reads and the words claimed for it; none for every word
    the block claims."""

    model_config = _CLOSED

    name: str = Field(..., pattern=r"^[a-z0-9_][a-z0-9_.-]{0,63}$")
    words: tuple[Word, ...] = Field((), max_length=len(WORDS))


class Contract(BaseModel):
    """The spec's data sets, lag bounds, terms and credential mode."""

    model_config = _CLOSED

    data_sets: tuple[DataSet, ...] = Field((), max_length=DATA_SETS_MAX)
    lag_bounds: LagBounds = LagBounds()
    terms: Terms | None = None
    credential_mode: Literal["service", "connected", "obo", "none"] = "service"

    @model_validator(mode="after")
    def _names_once(self) -> Contract:
        if len({d.name for d in self.data_sets}) != len(self.data_sets):
            raise ValueError("a data set is declared once")
        return self

    def wire(self) -> dict[str, Any]:
        """The commit's `contract`."""
        return self.model_dump(mode="json", exclude_none=True)


class Conformance(BaseModel):
    """What a spec claims and the evidence it is judged on: the recorded fixtures in an
    absolute directory, pinned by `fixtures_sha256` (`fixtures.fixtures_digest`), and the
    scopes its credential was granted. The block sits inside the spec, so its digest, and
    with it every fixture byte, moves the spec's digest."""

    model_config = _CLOSED

    words: tuple[Word, ...] = Field(..., min_length=1, max_length=len(WORDS))
    fixtures: str | None = Field(None, max_length=1024)
    fixtures_sha256: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    scopes: tuple[_Scope, ...] = Field((), max_length=32)
    contract: Contract | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Conformance:
        if len(set(self.words)) != len(self.words):
            raise ValueError("a word is claimed once")
        if (self.fixtures is None) != (self.fixtures_sha256 is None):
            raise ValueError("fixtures and fixtures_sha256 come together")
        if self.fixtures is not None and not PurePosixPath(self.fixtures).is_absolute():
            raise ValueError("fixtures is an absolute directory")
        return self

"""What a claimed turn binds a reader to, and the backend that supplies the reader."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from .page_step import NO_STEP, PageStep
from .sync_types import IdentityReader, SourceReader

if TYPE_CHECKING:
    from .conformance.harness import Subject


@dataclass(frozen=True)
class SyncBinding:
    """The source a claim answered, as its assignment registered it. `ref` and
    `generation` name the host's connection; `items` are the selected documents, or the
    one container of a `listed` source. `access` is `mirrored` for a source whose copies
    are read through their own access lists, read for at most `permission_lag_bound_s`
    seconds after the list was read upstream (0 for none named); `namespace`, as from a
    server that names none, for a source every reader of its namespace reads.
    `page_step` is how a mapped listing asks a failing page again."""

    org: str
    namespace: str
    name: str
    source_id: str
    reader: str
    profile_digest: str
    ref: str
    generation: int
    selection: str
    changed_since: bool
    items: tuple[str, ...]
    access: Literal["namespace", "mirrored"] = "namespace"
    permission_lag_bound_s: int = 0
    page_step: PageStep = NO_STEP


class SyncBackend(Protocol):
    """The side that holds the connection. `bind` answers the reader of one source, or
    raises `ReaderError` with the code the turn ends on before anything is read;
    `still_bound` says whether that binding still holds; `qualification_plan` answers
    what the conformance harness qualifies for the source, None when its spec claims no
    capability word; `declared_contract` answers the contract the bound spec declares,
    as a done commit sends it, None when it declares none; `link_pattern` the link
    pattern it declares, '' for none."""

    async def bind(self, binding: SyncBinding) -> SourceReader: ...

    async def still_bound(self, binding: SyncBinding) -> bool: ...

    def qualification_plan(self, binding: SyncBinding) -> Subject | None: ...

    def declared_contract(self, binding: SyncBinding) -> dict[str, Any] | None: ...

    def link_pattern(self, binding: SyncBinding) -> str: ...


@runtime_checkable
class ReadsIdentities(Protocol):
    """A backend that also reads sources' users and groups: its claims ask for identity
    turns, and `identity_reader` answers the reader of one source, None when it runs
    none for that source."""

    async def identity_reader(self, binding: SyncBinding) -> IdentityReader | None: ...

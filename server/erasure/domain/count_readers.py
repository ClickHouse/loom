"""Which of a namespace erasure's counts a caller with a principal is told, store by store
and step by step (docs/architecture/labels.md#erasure-receipts).

A namespace or namespace-list erasure's steps delete rows of the erased namespaces, of their
derived shadows and mirrors, of other namespaces that quote or link theirs, and of the whole
org (the idempotency cache, the instance transfers). A count is told to a caller only where
every row it takes is one the caller is served. That is decided from the caller's scope and
the state the request recorded before the steps ran (`CountState`), never from a row:

- the caller is an org admin of the org on its own token, with no narrowed audience
  (`Reader.org_admin`);
- the state was recorded before the steps and recorded again by the run that completed the
  saga (`CountState.at` is that run's completion stamp), so a saga an older build
  registered or completed has none;
- the org held no labelled row (`labels`, read from the store each time, never a process's
  cached answer): a label keeps a row of a derived shadow, or one that carries a removal,
  from a reader, and the count of any store such a row fed (a ledger of its reads, a row
  derived from it) would follow it;
- each erased name an org admin's own reach does not open by itself (`hidden`: a restricted
  namespace, a collection, a repository, a namespace under a default label) is still such a
  name, and the caller reads it (`Reader.reads_hidden`). A name that is no longer such a
  name, one deleted with the erasure for one, is not one the caller can be shown to read.

A saga that reached a mirror marks its row before the step that reaches it, and a marked
row answers codes alone (`receipts.codes_only`), so no state needs to say so.

Under those conditions a step or store of `Reach.SCOPE` takes only rows of the erased
namespaces that an org admin of the org is served; one of `Reach.PLATFORM` takes rows a
platform admin alone is served; any other one (rows of other namespaces, of the whole org,
rows an org admin is not served, or a step or store this table does not name) is told to no
caller with a principal. The conversation turns are among those: a caller reads another
writer's turns only within its session reach (`server/knowledge/domain/session_reach.py`),
which an org admin's role does not widen. A user erasure takes the user's rows in every
namespace, their own personal collection included, which no admin reads, so this table
names none of its steps or stores.

A completed receipt answers the counts the caller is told and cuts the rest (`Cut`): its
census found nothing, whoever reads it, so what it holds of the rest is each step's rows and
each store's. A receipt that did not complete answers none (`receipts.uncounted`): its
residue, census and failure reason count every store. Pure and I/O-free.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from server.erasure.domain.receipts import NONCURRENT_RESIDUE, PROCESS_CACHES

# The ledger row `detail` key of the state a namespace erasure's request recorded.
COUNT_STATE: Final = "count_state"
# A step's note where the answer leaves its rows out.
WITHHELD_NOTE: Final = "withheld"


class Reach(StrEnum):
    """Whose rows a step deletes or a store holds in a namespace erasure."""

    # Rows of the erased namespaces alone, their derived shadows included, each one an org
    # admin of the org is served.
    SCOPE = "scope"
    # Rows a platform admin alone is served.
    PLATFORM = "platform"


_S, _P = Reach.SCOPE, Reach.PLATFORM

# A namespace erasure's steps whose rows are counted where the scope's namespaces hold them:
# each deletes by the namespace column of the scope's names alone (`NS_EQ`, `ORG_NS`), rows
# an org admin reads. The step that drops the org's instance transfers takes whole bundles,
# which a platform admin alone reads (`instance.transfer.list`). Every other step is told to
# no caller with a principal: it deletes rows of other namespaces that quote or link the
# scope's, or of the whole org, or rows an org admin is not served (`conversations.tombstone`:
# other writers' turns, outside its session reach), or this table does not name it.
NAMESPACE_STEPS: Final[Mapping[str, Reach]] = MappingProxyType(
    {
        "memory.tombstone": _S,
        "memory_embeddings.tombstone": _S,
        "shared.tombstone": _S,
        "memory_versions.delete": _S,
        "memory_chunks.tombstone": _S,
        "chunks.supersede": _S,
        # The scope's originals and upload records, then its documents' rows: it counts the
        # rows of `loom.documents`, a document a legal hold keeps aside.
        "documents.tombstone": _S,
        "instance_transfers.drop": _P,
    }
)
# A namespace erasure's census keys and stores reached whose rows are counted as their step's
# are: each a census key the namespace predicate alone counts (`Substrate.ns_pred` and
# `ns_also` unset), owned by a step of the same reach. The document bucket's noncurrent
# versions are the scope's originals; the process caches count nothing.
NAMESPACE_STORES: Final[Mapping[str, Reach]] = MappingProxyType(
    {
        "loom.memory": _S,
        "loom.memory_embeddings": _S,
        "loom.shared": _S,
        "loom.memory_versions": _S,
        "loom.memory_chunks": _S,
        "loom.chunks": _S,
        "loom.documents": _S,
        "loom.document_blobs": _S,
        "loom.blob_uploads": _S,
        "loom.knowledge_uploads": _S,
        "loom.knowledge_ingestions": _S,
        "loom.knowledge_ingest_cancels": _S,
        "loom.datasets": _S,
        "loom.dataset_rows": _S,
        "loom.knowledge_held_items": _S,
        "objects.document_originals": _S,
        NONCURRENT_RESIDUE: _S,
        PROCESS_CACHES: _S,
        "loom.instance_transfer_orgs": _P,
    }
)
# The scopes the tables classify; every other scope's counts are told to no principal here.
SCOPES: Final = frozenset({"namespace", "namespace_list"})


@dataclass(frozen=True, slots=True)
class CountState:
    """What a namespace erasure's request recorded before its steps (`COUNT_STATE`): whether
    the org may hold a labelled row, and the erased names an org admin's own reach does not
    open by itself. `at` is the completion stamp (`receipts.reached_stamp`) of the run that
    recorded it again when it completed the saga; '' before that."""

    labels: bool
    hidden: tuple[str, ...]
    at: str = ""

    def as_detail(self) -> dict[str, Any]:
        return {"labels": self.labels, "hidden": list(self.hidden), "at": self.at}

    def joined(self, other: CountState, at: str) -> CountState:
        """The state with `other` recorded again over it, stamped `at`: a yes of either
        stays a yes, and the hidden names of both are kept."""
        return CountState(
            labels=self.labels or other.labels,
            hidden=tuple(sorted({*self.hidden, *other.hidden})),
            at=at,
        )

    def vouches(self, completed_stamp: str) -> bool:
        """Whether the state lets any count through: recorded again by the run that
        completed the saga at `completed_stamp`, in an org that held no labelled row."""
        return bool(self.at) and self.at == completed_stamp and not self.labels


def state_of(detail: str | Mapping[str, Any] | None) -> CountState | None:
    """The state a ledger row's `detail` holds; None for a row without one (an older
    build's, a scope that records none) or one in another shape."""
    if isinstance(detail, str):
        try:
            detail = json.loads(detail) if detail else {}
        except ValueError:
            return None
    return _shaped(detail.get(COUNT_STATE) if isinstance(detail, Mapping) else None)


def state_in(raw: str) -> CountState | None:
    """The state from its own JSON object, as a statement extracts it from `detail` ('' for
    a row without one); None as `state_of` answers None."""
    try:
        return _shaped(json.loads(raw)) if raw else None
    except ValueError:
        return None


def _shaped(raw: Any) -> CountState | None:
    if not isinstance(raw, Mapping):
        return None
    labels, hidden, at = (raw.get(k) for k in ("labels", "hidden", "at"))
    if not (
        isinstance(labels, bool)
        and isinstance(hidden, list)
        and all(isinstance(n, str) for n in hidden)
        and isinstance(at, str)
    ):
        return None
    return CountState(labels, tuple(hidden), at)


@dataclass(frozen=True, slots=True)
class Reader:
    """The caller's scope, as a receipt's counts are decided on it: an org admin of the
    receipt's org on its own token with no narrowed audience, a platform admin, and
    whether it reads each hidden name of the receipt's state."""

    org_admin: bool
    platform_admin: bool
    reads_hidden: bool


@dataclass(frozen=True, slots=True)
class Cut:
    """The steps and stores of a receipt whose counts the caller is not told; both empty
    for a receipt it is told whole."""

    steps: frozenset[str]
    stores: frozenset[str]

    @property
    def whole(self) -> bool:
        return not (self.steps or self.stores)


def cut_for(
    scope_type: str,
    status: str,
    state: CountState,
    reader: Reader,
    *,
    completed_stamp: str,
    steps: Iterable[str],
    stores: Iterable[str],
) -> Cut | None:
    """The counts of a receipt of `scope_type` and `status`, with `steps` and `stores`
    (census keys and stores reached), that `reader` is not told; None when it is told
    none, as for every receipt that did not complete. See the module docstring."""
    if scope_type not in SCOPES or status != "completed":
        return None
    if not (state.vouches(completed_stamp) and reader.org_admin and reader.reads_hidden):
        return None
    told = {Reach.SCOPE, *([Reach.PLATFORM] if reader.platform_admin else [])}
    return Cut(
        steps=frozenset(s for s in steps if NAMESPACE_STEPS.get(s) not in told),
        stores=frozenset(k for k in stores if NAMESPACE_STORES.get(k) not in told),
    )


def apply_cut(receipt: dict[str, Any], cut: Cut) -> dict[str, Any]:
    """A receipt or an answer told as `cut` leaves it (not whole): each step it names
    without its rows (`rows_affected` 0, its note `WITHHELD_NOTE` where it has none), each
    store reached it names, or whose step it names, without its residue and rows, no
    census, whose keys it may name, and no count of the rows of other namespaces a label
    reach plan left outside (`derived_outside_scope`); `counts_withheld` says counts are
    left out. A receipt told whole is returned as it is."""
    if cut.whole:
        return receipt
    result = dict(receipt)
    if isinstance(result.get("steps"), list):
        result["steps"] = [
            {**s, "rows_affected": 0, "notes": s.get("notes") or WITHHELD_NOTE}
            if s.get("step") in cut.steps
            else s
            for s in result["steps"]
        ]
    if isinstance(result.get("copies_reached"), list):
        result["copies_reached"] = [
            {**e, "residue": None, "rows": None}
            if e.get("store") in cut.stores or (e.get("step") or "") in cut.steps
            else e
            for e in result["copies_reached"]
        ]
    for name in ("census", "derived_outside_scope"):
        if name in result:
            result[name] = None
    if "counts_withheld" in result:
        result["counts_withheld"] = True
    return result


__all__ = [
    "COUNT_STATE",
    "NAMESPACE_STEPS",
    "NAMESPACE_STORES",
    "SCOPES",
    "WITHHELD_NOTE",
    "CountState",
    "Cut",
    "Reach",
    "Reader",
    "apply_cut",
    "cut_for",
    "state_in",
    "state_of",
]

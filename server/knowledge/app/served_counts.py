"""Whether an op that counts every document of a namespace may answer its counts, and what
its audit row records (docs/architecture/labels.md#counts-over-every-document): a source
removal's and the previews of a retention change and of an exclusion rule. Each counts
every document it reaches, those its caller is not served included, since that is what it
deletes. So the counts go to a caller whose label scope keeps every row of the namespace
(`counts_whole`) and to no other caller in part, decided by the label state alone before
any count is read. The audit row records the counts whole, whoever sent the op (`answered`,
`whole`), beside the keyed hash of each label set of the namespace's shadow and each lapsed
removal entry of the namespace they were decided under (`labels`), and each reader is
served them where its labels hide no row they count (`served_counts.audit_subject`,
`legal_holds.audit_counts_shown`)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from typing import Any, Final

from pydantic import BaseModel

from server.auth import context as auth_context
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.observability import audit

# The label of the keyed hash an audit row names a label set or a removal entry by
# (`label_hmac`): a protocol constant, since another label gives every stored row another
# value and no reader then reads what a row names.
LABEL_AUDIT_LABEL: Final = b"counted-label-audit"
# not a setting: the label sets and removal entries one audit row names, which bounds the
# row; past it the row names none and serves its counts to no reader with a caller
LABELS_RECORDED_MAX: Final = 1_000
# The hex characters of a keyed hash a row keeps: as wide as a label set's id.
_HMAC_CHARS: Final = 16

# What this request's audit row names the label state its counts are decided under by
# (`labels`). Unset, or where the label state cannot vouch for it, None.
_labels: ContextVar[list[str] | None] = ContextVar("loom_served_counts_labels", default=None)
# This request's answer before a count was cut from it (`answered`).
_whole: ContextVar[Mapping[str, Any] | None] = ContextVar("loom_served_counts_whole", default=None)


async def counts_whole(org: str, namespace: str) -> bool:
    """Whether the request's caller is answered counts over every document of `namespace`:
    its label scope keeps every row there and in the derived shadow
    (`label_scope.keeps_every_row`). A request with no caller (auth off) has no reader to
    hide a row from, and is. Keeps, for the audit row, the label state the scope was built
    from (`labels`)."""
    scope = await label_scope.scope(org, [namespace])
    _labels.set(_recorded(org, namespace, scope))
    _whole.set(None)
    return label_scope.keeps_every_row(scope, namespace)


def _recorded(org: str, namespace: str, scope: LabelScope) -> list[str] | None:
    """The keyed hash of each label set of `namespace`'s shadow the loader found for
    `scope` and of each removal entry of `namespace` whose rule lapsed, whoever may read
    or hold it, sorted (`label_hmac`). None for a request with no caller, whose scope loads
    no set, a label state that could not be read, a shadow whose sets were not read whole,
    and more than `LABELS_RECORDED_MAX` of them."""
    shadow = naming.shadow_of(namespace)
    if auth_context.current_auth() is None or scope.summary_unread or scope.shadows_unread:
        return None
    if shadow in scope.capped:
        return None
    sets = scope.loaded.get(shadow, frozenset())
    lapsed = {*scope.unheld.get(namespace, ()), *scope.lapsed_held.get(namespace, ())}
    if len(sets) + len(lapsed) > LABELS_RECORDED_MAX:
        return None
    return sorted(_hmacs(org, namespace, sets, lapsed))


def read_labels(org: str, namespace: str, scope: LabelScope) -> frozenset[str]:
    """The keyed hash of each label set of `namespace`'s shadow `scope` reads and of each
    lapsed removal entry of `namespace` it holds (`label_hmac`); none where it reads or
    holds more than `LABELS_RECORDED_MAX`, more than any row names."""
    sets = scope.shadows.get(naming.shadow_of(namespace), ())
    held = scope.lapsed_held.get(namespace, ())
    if len(sets) + len(held) > LABELS_RECORDED_MAX:
        return frozenset()
    return frozenset(_hmacs(org, namespace, sets, held))


def _hmacs(org: str, namespace: str, sets: Iterable[int], entries: Iterable[str]) -> set[str]:
    return {label_hmac(org, namespace, f"set:{i}") for i in sets} | {
        label_hmac(org, namespace, f"removal:{e}") for e in entries
    }


def label_hmac(org: str, namespace: str, label: str) -> str:
    """The keyed hash an audit row filed under `namespace` names `label` by, a label set of
    its shadow (`set:<id>`) or a removal entry of it (`removal:<entry>`): the first
    `_HMAC_CHARS` hex characters of the HMAC-SHA-256 of the compact JSON
    `[org, namespace, label]` under the key `audit.keyed` derives from the root secret and
    `LABEL_AUDIT_LABEL`. A set's id is a hash of its entries, and an entry names a
    namespace, either of which a reader could confirm a guess against; this they cannot."""
    scoped = json.dumps([org, namespace, label], separators=(",", ":"), ensure_ascii=False)
    return audit.keyed(LABEL_AUDIT_LABEL, scoped)[:_HMAC_CHARS]


def labels() -> list[str] | None:
    """What this request's audit row names the label state its counts were decided under
    by (`counts_whole`); None where it names none."""
    return _labels.get()


async def held_back(org: str) -> None:
    """Before an op's first statement: where the org may hold a labelled row
    (`label_scope.may_hold_labelled_rows`, a yes when its label state cannot be read),
    hold the request's store figures back (`request_work.withhold_store_parts`), since its
    reads take every row of the namespace whatever the caller reads."""
    if await label_scope.may_hold_labelled_rows(org):
        request_work.withhold_store_parts()


def answered[T: BaseModel](out: T) -> T:
    """Keep `out`, the op's answer before any count is cut from it for its caller, for the
    audit row, which records the counts it holds whoever the caller (`whole`). Returns
    `out`."""
    _whole.set(out.model_dump(mode="json"))
    return out


def whole(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """The answer this request kept before a count was cut from it (`answered`), else
    `response`: what its audit row reads the counts from."""
    kept = _whole.get()
    return response if kept is None else kept

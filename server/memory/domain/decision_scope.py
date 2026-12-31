"""The scope a mined decision is one record in (docs/architecture/decision-lineage.md,
Versions and scopes, Per-item decisions): a namespace, or, for a decision mined from a
per-item item, the item's list origin inside the namespace's mirror. A candidate is placed
only onto the extractor's decisions of its own scope, and a version carries its target's
scope. A per-item decision's key adds its list origin to the namespace key, so two list
origins stating one decision keep two decisions. Pure: no I/O."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.memory.domain.decision_schema import ITEM_KEY_HEX, SCHEMA_NAME, SCOPE_KEY_HEX
from server.memory.domain.record_identity import canonical_record_key

# The gate of per-item decisions: a per-item document is mined into its namespace's mirror
# only once every live process runs it, since an older one reads no decision in a mirror
# through its item's list (schemas/migrations/519_decision_scope_gate.sql).
DECISION_SCOPE_MIGRATION: Final = 519
# The gate of a narrowing's key forms (`under_origin` for a part's copy, the same key for a
# decision moved whole): written only once every live process runs it, since an older one
# copies a part after the decision's whole key (`after_key`) and moves a decision under its
# own key (schemas/migrations/534_decision_narrowing_keys_gate.sql).
DECISION_NARROWING_KEYS_MIGRATION: Final = 534


@dataclass(frozen=True, slots=True)
class Scope:
    namespace: str  # the collection the decision is read on
    list_origin: str  # '' for the namespace scope; else the list origin id
    store: str  # the namespace the rows live in: the collection, or its mirror

    @property
    def value(self) -> str:
        """The record key `scope` of a decision of this scope: '' for the namespace."""
        return self.list_origin

    @property
    def per_item(self) -> bool:
        """Whether this is a list origin's scope, whose decisions live in the mirror."""
        return bool(self.list_origin)

    def key(self, category: str, scenario: str) -> str:
        """The key a new decision of this scope with `category` and `scenario` takes: the
        namespace key (`decision_key`), or a per-item decision's (`item_key`)."""
        if self.per_item:
            return item_key(category, scenario, self.list_origin)
        return decision_key(category, scenario)


def scope_of(namespace: str) -> Scope:
    """The scope of a document of `namespace` read by every reader of it: the namespace."""
    return Scope(namespace=namespace, list_origin="", store=namespace)


def item_scope(collection: str, mirror: str, origin: str, address: str) -> Scope:
    """The scope of a per-item document at `address` in `collection`'s `mirror`: the list
    origin its stored list names (`origin`), else the item's own address, which merges
    nothing across items and so never widens."""
    return Scope(namespace=collection, list_origin=origin or address, store=mirror)


def scope_value(record: Mapping[str, Any]) -> str:
    """The scope a stored decision record names; '' (the namespace) when none."""
    return str(record.get("scope") or "")


def decision_key(category: str, scenario: str) -> str:
    """A namespace-scope decision's key, from its category and scenario: the derivation
    the record plane uses for identity fields, so record and memory row share one key."""
    return canonical_record_key(SCHEMA_NAME, {"category": category, "scenario": scenario})


def item_key(category: str, scenario: str, list_origin: str) -> str:
    """A per-item decision's key: the namespace key with the first 16 hex of the list
    origin's digest (`under_origin`). Derived once, at the decision's first write, and
    kept for its life."""
    return under_origin(decision_key(category, scenario), list_origin)


def under_origin(key: str, list_origin: str) -> str:
    """The namespace key `key` starts with, with the first 16 hex of `list_origin`'s
    digest: a per-item decision's key from a namespace key, as a narrowing derives the
    key of a part it takes off a collection's decision from that decision's key, which
    may already carry a list origin's digest (a per-item decision a widening moved into
    the collection) or a scope's (`disambiguated`): the key the item's mining derives, and
    one `is_item_key` reads."""
    return f"{key.partition('~')[0]}~{_digest(list_origin, ITEM_KEY_HEX)}"


def after_key(key: str, list_origin: str) -> str:
    """`key` whole with the first 16 hex of `list_origin`'s digest after it: where a
    narrowing copies a part of the decision at `key` until every live process derives that
    key from the base key (`under_origin`, `DECISION_NARROWING_KEYS_MIGRATION`). The two are
    one key for a key with no suffix."""
    return f"{key}~{_digest(list_origin, ITEM_KEY_HEX)}"


def disambiguated(key: str, scope: Scope) -> str:
    """`key` with `scope` as a further identity field: '~s' and 8 hex of the scope's
    digest, for a new decision whose key a decision of the collection's other store
    holds, so (collection, key) still names one decision, and for the part a narrowing
    splits off a collection's decision whose key the decision the mirror mined from the
    part's item holds."""
    named = f"{scope.namespace}\n{scope.list_origin}"
    return f"{key}~s{_digest(named, SCOPE_KEY_HEX)}"


def _digest(text: str, hex_digits: int) -> str:
    """`hex_digits` hex of the sha256 of `text` as UTF-8, over any text: half of a
    surrogate pair is encoded as the three bytes of its code point, as a decision's
    digests encode one (`decision_digest`). Every other text is encoded as strict UTF-8
    encodes it, so its key is unchanged."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:hex_digits]

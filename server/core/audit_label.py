"""The label of a row an audit row records, and which audit rows a reader is served.

An audit row is filed under the namespace its op names, and a reader of that namespace may
list it (`audit.list`, a namespace snapshot's audit tail, `erasure.export`, the audit chain
of `memory.lineage`). A row stored in a derived shadow, or carrying a removal, is served
only to a reader the label scope admits (docs/architecture/labels.md), so the audit row of
a write, removal or read of such a row carries the row's label in its subject under
`FIELD`: the namespace the row is stored under and its label columns, one entry for each
labelled row the audit row names. A reader is served the audit row only when its label
scope admits every label there (`served`), and never the labels themselves
(`without_labels`).

A receipt that names its rows sets the field itself (`subject_field`), empty when none is
labelled, and an empty field is not stored. Any other audit row of a request or worker pass
takes the labels of the labelled rows the request noted (`note`, `stored_subject`) that its
own subject names: a row of its org and target whose key, id, URI or content hash is a value
of the subject. The row builders note the rows a request writes, and the reads that serve a
request its rows note the rows they serve, so the audit row of an op that writes nothing
carries the label of the row it read. So a label rides only an audit row that would name
its row, and an audit row that names no labelled row is served to every reader of its
namespace. The rows a write or delete leaves behind without serving them to its caller,
versions under the other name or hidden from it, are written `unnoted`: no audit row of the
request names them.

A note also marks the request as one that touched a labelled row
(`request_work.note_labelled_row`), whatever identifiers the row carries (a working-memory
block, which no audit row names, too): its ledger row keeps no payload.

A per-item decision is stored in a collection's mirror with no label, and only a reader
the current list of the item it governs from admits reads it
(docs/architecture/decision-lineage.md, Per-item decisions), while the audit row of its
read is filed under the collection. So that row carries, beside the decision's own label,
the entry of that item (`item_entry`, `per_item_field`): an entry of the collection's
shadow with no label set, and the item under `ITEMS` by its mirror and the SHA-256 of its
address there. An address can hold an upstream title's words, a person's name among them,
and the audit row outlives the item and every erasure, so the row stores no address. A
reader is served the row only when the current list of every item such an entry names
admits it: the item is found again among its mirror's copies by that hash
(`install_item_addresses`) and checked as a label's per-item entries are checked
(`label_scope.item_check`), for a request that serves the per-item rows its check admits
and that is its caller's own read under no audience, the one read a per-item decision is
served to (`install_copies_check`). An item no copy is found for, a check that cannot
answer, or no check, serves the row to nobody. The item rides a label entry so that a
build that does not read `ITEMS` judges it by its columns, which no label scope admits,
serves the row to nobody, and serves no reader the entry (`without_labels`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Final, NamedTuple

from server.core import label_scope, naming, per_item_scope, request_work
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.label_scope import ItemRef
from server.core.logging_config import log_value
from server.core.per_item_scope import Items, Rows

log = logging.getLogger(__name__)

# The subject field that holds the labels of the rows an audit row names.
FIELD: Final = "row_labels"
# The key of a label entry that holds the items a per-item decision is read through
# (`item_entry`): each item's mirror and the SHA-256 of its address there.
ITEMS: Final = "items"
# The key of an item of `ITEMS` that names its address, by its hash (`address_sha256`).
_ADDRESS: Final = "address_sha256"
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
# The columns that identify a noted row to an audit subject that names it.
_IDENTIFIERS: Final = ("memory_key", "memory_id", "source_uri", "doc_id", "content_sha256")
# Set inside `unnoted`: the rows written there are noted for no audit row.
_unnoted: ContextVar[bool] = ContextVar("audit_label_unnoted", default=False)
# The label columns a label entry carries: what `label_scope.admits` judges a row by.
_COLUMNS: Final[Mapping[str, Any]] = {
    "input_namespaces": (),
    "label_set_id": 0,
    "reach_removed": (),
}


def label_of(row: object, namespace: str = "") -> dict[str, Any] | None:
    """The label entry of `row` (a mapping of column to value, or an object with the
    columns as attributes): the namespace it is stored under (`namespace`, else the row's
    own) and its label columns. A row with a label set is stored in its target's shadow
    (`labels.store_namespace`), so it is named so whatever name a read presented it under.
    None for a row every reader of its namespace reads: stored in its target with no label
    set and no removal."""
    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
    stored = namespace or str(get("namespace", "") or "")
    columns = label_scope.carried(row, _COLUMNS)
    if columns["label_set_id"]:
        stored = naming.shadow_of(naming.target_of(stored))
    elif not naming.is_shadow(stored) and not columns["reach_removed"]:
        return None
    return {"namespace": stored, **columns}


def subject_field(*rows: object, namespace: str = "") -> dict[str, list[dict[str, Any]]]:
    """`{FIELD: [...]}` with the label entry of each labelled row of `rows`, once each, for
    a receipt that names those rows: empty when none is labelled, which keeps the labels
    the request noted of other rows off it (`stored_subject`). `namespace`: the name every row
    is stored under, for rows that do not carry it."""
    labels: list[dict[str, Any]] = []
    for row in rows:
        label = label_of(row, namespace)
        if label is not None and label not in labels:
            labels.append(label)
    return {FIELD: labels}


def address_sha256(address: str) -> str:
    """The hex SHA-256 of `address`, its UTF-8 as stored, never normalized: the hash an
    audit row names a document by (`removal_audit.address_sha256`)."""
    return hashlib.sha256(address.encode("utf-8")).hexdigest()


class NamedItem(NamedTuple):
    """An item an entry of `ITEMS` names: its mirror and the SHA-256 of its address."""

    mirror: str
    address_sha256: str


def item_entry(collection: str, mirror: str, item: str) -> dict[str, Any]:
    """The label entry of `item`, the address in `collection`'s `mirror` of the item a
    per-item decision is read through (`decision_mirror.governing_item`), for the audit
    row, filed under `collection`, of a read of that decision: an entry of the
    collection's shadow, where a row derived from the item is stored, with no label set
    and the item under `ITEMS` by its mirror and the SHA-256 of its address, which may
    hold an upstream title's words. A reader is served the row only once the item's
    current list admits it (`served`). A build that does not read `ITEMS` judges the
    entry by its columns, which no label scope admits, so it serves the row to nobody."""
    return {
        "namespace": naming.shadow_of(collection),
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        ITEMS: [{"mirror": mirror, _ADDRESS: address_sha256(item)}],
    }


def per_item_field(
    row: object, collection: str, mirror: str, item: str
) -> dict[str, list[dict[str, Any]]]:
    """`subject_field(row)` for the audit row, filed under `collection`, of a read of
    `row`, a per-item decision of `collection`'s `mirror` read through `item`: with the
    entry of that item (`item_entry`) beside the row's own label, so that only a reader
    the item's current list admits is served the row. With `item` '', the read of any
    other row: `subject_field(row)` alone."""
    field = subject_field(row)
    if item:
        field[FIELD].append(item_entry(collection, mirror, item))
    return field


@contextmanager
def unnoted() -> Iterator[None]:
    """Note no row written inside: the versions a keyed write or delete leaves behind that
    its caller is not answered about, under the other name or hidden from it. No audit row
    of the request names them, so none takes their labels, and a caller's own row of a
    plain key is listed as it would be with no such version."""
    token = _unnoted.set(True)
    try:
        yield
    finally:
        _unnoted.reset(token)


def note(row: object, namespace: str = "") -> None:
    """Note `row`'s label for the audit rows of the current request or worker pass that
    name it (`stored_subject`), when the row is labelled (`label_of`): under its org, its
    target and each identifier it carries. Nothing outside a request or pass, or inside
    `unnoted`. A row noted marks the request as one that touched a labelled row
    (`request_work.note_labelled_row`)."""
    label = label_of(row, namespace)
    noted = request_work.row_labels()
    if label is None or noted is None or _unnoted.get():
        return
    request_work.note_labelled_row()
    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
    org = str(get("org", "") or "")
    target = naming.target_of(str(label["namespace"]))
    for column in _IDENTIFIERS:
        value = str(get(column, "") or "")
        if value:
            labels = noted.setdefault((org, target, value), [])
            if label not in labels:
                labels.append(label)


async def note_admitted(org: str, target: str, *rows: object) -> None:
    """`note` each of `rows` that the request's label scope of `target` admits
    (`label_scope.admits`), for a read with no label condition, which may find a row its
    caller is not served: a note of that row would drop the caller's audit row of the call
    from its own audit list, which would tell it the row exists. The scope is loaded only
    when there is a labelled row to note."""
    if request_work.row_labels() is None or _unnoted.get():
        return
    labelled = [row for row in rows if label_of(row) is not None]
    if not labelled:
        return
    scope = await label_scope.scope(org, [target])
    for row in labelled:
        if label_scope.admits(row, scope):
            note(row)


def _named(value: Any, out: set[str], depth: int = 0) -> set[str]:
    """Every string a subject holds as a value, at any depth up to eight."""
    if isinstance(value, str):
        out.add(value)
    elif isinstance(value, uuid.UUID):
        out.add(str(value))
    elif depth < 8 and isinstance(value, Mapping):
        for v in value.values():
            _named(v, out, depth + 1)
    elif depth < 8 and isinstance(value, list | tuple):
        for v in value:
            _named(v, out, depth + 1)
    return out


def stored_subject(org: str, namespace: str, subject: Any) -> Any:
    """`subject` as an audit row of `org` and `namespace` stores it. An object subject that
    sets `FIELD` keeps the labels it sets and drops the field when it sets none, so the row
    of an unlabelled write is stored as it was before labels. One that does not set it
    takes the labels the current request noted of the rows of `namespace`'s target that it
    names by a value. Any other subject as given."""
    if not isinstance(subject, dict):
        return subject
    if FIELD in subject:
        return subject if subject[FIELD] else {k: v for k, v in subject.items() if k != FIELD}
    noted = request_work.row_labels()
    if not noted:
        return subject
    target = naming.target_of(namespace)
    mine: list[dict[str, Any]] = []
    for value in sorted(_named(subject, set())):
        for label in noted.get((org, target, value), ()):
            if label not in mine:
                mine.append(label)
    return {**subject, FIELD: mine} if mine else subject


class _Entries(NamedTuple):
    """What a stored subject carries of the rows it names: the label entries of its
    labelled rows, and the items the entries of its per-item decisions name
    (`item_entry`) with the collections those entries are filed for."""

    labels: list[Mapping[str, Any]]
    items: frozenset[NamedItem]
    collections: frozenset[str]


_NO_ENTRIES: Final = _Entries([], frozenset(), frozenset())


def _entries(subject: str) -> _Entries | None:
    """The label entries and items of a stored subject; none for a subject with no label.
    None for one whose labels cannot be read, which no reader is served."""
    if FIELD not in subject:
        return _NO_ENTRIES
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    entries = parsed.get(FIELD, [])
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("namespace"), str) for entry in entries
    ):
        return None
    labels: list[Mapping[str, Any]] = []
    items: set[NamedItem] = set()
    collections: set[str] = set()
    for entry in entries:
        if ITEMS not in entry:
            labels.append(entry)
        elif (named := _items(entry[ITEMS])) is None:
            return None
        else:
            items |= named
            collections.add(naming.target_of(entry["namespace"]))
    return _Entries(labels, frozenset(items), frozenset(collections))


def _items(entries: Any) -> frozenset[NamedItem] | None:
    """The items an entry's `ITEMS` names; None for none, and when one of them names no
    mirror or no address hash."""
    if not isinstance(entries, list) or not entries:
        return None
    items: set[NamedItem] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        mirror, digest = entry.get("mirror"), entry.get(_ADDRESS)
        if not (
            isinstance(mirror, str)
            and mirror
            and isinstance(digest, str)
            and _SHA256_HEX.fullmatch(digest)
        ):
            return None
        items.add(NamedItem(mirror, digest))
    return frozenset(items)


async def served(org: str, subjects: Sequence[str]) -> list[bool]:
    """For each audit subject of `org` (its JSON as stored), whether the current request is
    served it: the request's label scope of each label's target admits that label, as it
    admits the row (`label_scope.admits`), and the current list of each item an entry of
    a per-item decision names admits the request (`_items_admitted`, one check for the
    items of every subject), whatever the entry's columns. A subject that carries no label
    is served, and one whose labels cannot be read is not. A request with no caller reads
    the plain filter and is served no subject with a label."""
    parsed = [_entries(s) for s in subjects]
    targets = sorted(
        {naming.target_of(str(label["namespace"])) for e in parsed if e for label in e.labels}
    )
    scopes = {target: await label_scope.scope(org, [target]) for target in targets}
    items = sorted({item for e in parsed if e for item in e.items})
    collections = sorted({c for e in parsed if e for c in e.collections})
    admitted = await _items_admitted(org, collections, items) if items else frozenset()
    return [
        e is not None
        and all(
            label_scope.admits(label, scopes[naming.target_of(str(label["namespace"]))])
            for label in e.labels
        )
        and e.items <= admitted
        for e in parsed
    ]


# Whether the current request is its caller's own read of the collections named under no
# audience, the one read a per-item decision is served to (`source_access.serves_copies`):
# a bot's read under a group audience, which a label's per-item entries admit through its
# bindings, reads no per-item decision, so it is served no audit row of one's read. The
# knowledge plane installs it at boot (`install_copies_check`); without one no such row is
# served.
_copies_check: Callable[[Sequence[str]], bool] | None = None

# The items (`ItemRef`) of the copies whose mirror and address hash an entry names
# (`NamedItem`): what the check reads each named item as. The knowledge plane installs it at
# boot (`install_item_addresses`); without one no such row is served.
ItemAddresses = Callable[[str, Sequence[NamedItem]], Awaitable[Collection[ItemRef]]]
_item_addresses: ItemAddresses | None = None


def install_copies_check(fn: Callable[[Sequence[str]], bool]) -> None:
    """Set the check of whether a request reads per-item decisions at all."""
    global _copies_check
    _copies_check = fn


def install_item_addresses(fn: ItemAddresses) -> None:
    """Set the read of the copies an entry's items name."""
    global _item_addresses
    _item_addresses = fn


async def _items_admitted(
    org: str, collections: Sequence[str], named: Sequence[NamedItem]
) -> frozenset[NamedItem]:
    """The items of `named`, read through by per-item decisions of `collections`, whose
    current list admits the current request: each read as the copy of its mirror whose
    address it names by hash (`_item_addresses`), by the check a label's per-item entries
    are read through (`label_scope.item_check`), under no wider per-item scope than the
    request's. The empty set for a request that does not serve the per-item rows its check
    admits (`per_item_scope.current`, `label_scope.request_mode`), and for one a per-item
    decision of `collections` is not read by (`_copies_check`). The read and the check
    mark nothing and run as private work, as a per-item decision's check does
    (`decision_mirror.admit`), so a refusal adds nothing to the answer's `Server-Timing`;
    the request is marked as one that read a mirror once an item is admitted, and none is
    admitted outside a request, where no answer can be marked. The empty set, too, with
    no check or no read of the copies installed, and when the check could not verify its
    answer or the read or the check failed; an item no copy is found for is never
    admitted."""
    check, copies, addresses = label_scope.item_check(), _copies_check, _item_addresses
    scope = per_item_scope.current()
    if (
        check is None
        or copies is None
        or addresses is None
        or scope.items is not Items.ADMITTED
        or label_scope.request_mode() is not Rows.ADMITTED
        or not copies(collections)
    ):
        return frozenset()
    found = None
    try:
        # As the label scope's own check: no read it makes checks items again.
        with (
            per_item_scope.bound(replace(scope, checks_rows=True), carries=False),
            label_scope.per_item_ceiling(Rows.NONE),
            private_work(),
        ):
            items = sorted(set(await addresses(org, named)))
            found = await check(org, items) if items else None
    except Exception as e:  # noqa: BLE001 — an item no check verified lists its rows to no one
        log.warning("audit item check of org %s failed: %s", log_value(org), error_summary(e))
    if found is None or not found.admitted or not request_work.mark_mirrored():
        return frozenset()
    admitted = {NamedItem(i.mirror, address_sha256(i.source_uri)) for i in found.admitted}
    return frozenset(admitted.intersection(named))


# What starts a `derived_from` reference to a document, which may name a per-item item.
_DOCUMENT_REF: Final = "knowledge:"


def without_items(subject: str) -> str:
    """A stored subject without the documents its write cited: each `knowledge:` reference
    of a `derived_from` list, at its top level and under each entry of its `labels`, any of
    which may name a per-item item. A subject that names none is returned as stored, byte
    for byte."""
    if _DOCUMENT_REF not in subject:
        return subject
    try:
        parsed = json.loads(subject)
    except ValueError:
        return subject
    if not isinstance(parsed, dict) or not _drop_documents(parsed):
        return subject
    return json.dumps(parsed, sort_keys=True, default=str)


def _drop_documents(fields: dict[str, Any]) -> bool:
    """Take the document references out of `fields` in place; whether any was there."""
    changed = False
    cited = fields.get("derived_from")
    if isinstance(cited, list):
        kept = [r for r in cited if not (isinstance(r, str) and r.startswith(_DOCUMENT_REF))]
        if len(kept) != len(cited):
            fields["derived_from"] = kept
            changed = True
    entries = fields.get("labels")
    if isinstance(entries, dict):
        for entry in entries.values():
            if isinstance(entry, dict):
                changed = _drop_documents(entry) or changed
    return changed


def without_labels(subject: str) -> str:
    """A stored subject as a reader is served it: without `FIELD`, which names the shadow a
    row is stored in, the namespaces of its label and the mirror and address hash of an
    item a per-item decision is read through. A subject without the field is returned as
    stored, byte for byte."""
    if FIELD not in subject:
        return subject
    try:
        parsed = json.loads(subject)
    except ValueError:
        return subject
    if not isinstance(parsed, dict) or FIELD not in parsed:
        return subject
    parsed.pop(FIELD)
    return json.dumps(parsed, sort_keys=True, default=str)

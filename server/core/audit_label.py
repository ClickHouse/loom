"""The label of a row an audit row records, and which audit rows a reader is served.

An audit row is filed under the namespace its op names, and a reader of that namespace may
list it (`audit.list`, a namespace snapshot's audit tail, `erasure.export`, the audit chain
of `memory.lineage`). A row stored in a derived shadow, or carrying a removal, is served
only to a reader the label scope admits (docs/architecture/labels.md), so the audit row of
a write, removal or read of such a row carries the row's label in its subject under
`FIELD`: the namespace the row is stored under and its label columns, one entry for each
labelled row the audit row names or counts. A reader is served the audit row only when its
label scope admits every label there (`served`), and never the labels themselves
(`without_labels`). An audit row that names or counts a namespace's documents but carries
no label is served only where the scope leaves no row of its namespace out
(`whole_namespaces`).

A receipt that names or counts its rows sets the field itself (`subject_field`), empty when
none is labelled, and an empty field is not stored. Any other audit row of a request or
worker pass takes the labels of the labelled rows the request noted (`note`,
`stored_subject`) that its own subject names: a row of its org and target whose key, id,
URI or content hash is a value of the subject. The row builders note the rows a request
writes, and the reads that serve a request its rows note the rows they serve, so the audit
row of an op that writes nothing carries the label of the row it read. So a label rides
only an audit row that would name its row, and an audit row that names no labelled row is
served to every reader of its namespace. An audit row that names a row the request may not
have noted, such as a decision an act of the cascade wrote nothing to, or one
`loom decisions extract` changed outside any request, takes that row's entry beside the
noted ones (`with_labels`). The rows a write or delete leaves behind without serving them
to its caller, versions under the other name or hidden from it, are written `unnoted`: no
audit row of the request names them.

A note also marks the request as one that touched a labelled row
(`request_work.note_labelled_row`), whatever identifiers the row carries (a working-memory
block, which no audit row names, too): its ledger row keeps no payload.

A per-item decision is stored in a collection's mirror with no label, and only a reader
the current list of the item it governs from admits reads it
(docs/architecture/decision-lineage.md, Per-item decisions), while the audit row of its
read or review is filed under the collection. So that row carries, beside the decision's own label,
the entry of that item (`item_entry`, `per_item_field`): an entry of the collection's
shadow with no label set, and the item under `ITEMS` by its mirror and a keyed hash of its
address there (`decision_mirror.item_hmac`). An address can hold an upstream title's
words, a person's name among them, and the audit row outlives the item and every erasure,
so the row stores no address. A reader is served the row only while it would be served the
decision the subject names (`memory_key`): the decision's own check admits it now through
the collection's live mirror (`install_decision_items`), for a request that serves the
per-item rows its check admits and that is its caller's own read under no audience, the
one read a per-item decision is served to (`install_copies_check`), and the item the
decision governs from has the keyed hash the entry holds. A decision purged or moved out
of the mirror, one that governs from another item now, a mirror the collection's reads no
longer fold in, a check that cannot answer, or no check, serves the row to nobody. The
answer that serves such a row is marked as one that read a mirror (`answered`), once its
rows are known, as is one that serves a row whose label set its label scope reads through
items: a row the check admits that the answer reads past and leaves out marks nothing. The
item rides a label entry so that a build that does not read `ITEMS` judges it by its
columns, which no label scope admits, serves the row to nobody, and serves no reader the
entry (`without_labels`). The row of a review of such a decision that names what let the
caller review it (`PER_ITEM_REVIEW`) and carries no item entry, as a build that wrote none
stored it, cannot be judged against the item's list, so it too is served to nobody.

A subject keeps no `source_resource_id` that cites a document (`knowledge:`), which may
name a per-item item by its address (`stored_subject`). The `derived_from` references of a
write's row are chosen where its label is known (`labels.audited_refs`), and a subject that
leaves the server keeps no document reference of either (`without_items`).

A statement that counts audit rows reads each row's labels with `LABELS_SQL` and counts
only the rows whose labels the request is served (`served_labels`), so a count tells a
reader of no row it would not be served. One that reads the distinct labels of its rows
reads them with `COUNTED_LABELS_SQL`, which makes every label that holds an item entry one
list.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Final, NamedTuple

from server.core import label_scope, naming, per_item_scope, request_work
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.label_scope import LabelScope
from server.core.logging_config import log_value
from server.core.per_item_scope import Items, Rows
from server.core.sql_literal import sql_string

log = logging.getLogger(__name__)

# The subject field that holds the labels of the rows an audit row names.
FIELD: Final = "row_labels"
# The key of a label entry that holds the items a per-item decision is read through
# (`item_entry`): each item's mirror and the keyed hash of its address there.
ITEMS: Final = "items"
# The subject key that only the audit row of a `decision.review` of a per-item decision
# sets, naming what let the caller review it (`decision_review.review_audit_subject`). A
# row that sets it and carries no item entry, as a build that wrote no entry stored it,
# cannot be judged against the item's list, so no reader is served it (`_entries`).
PER_ITEM_REVIEW: Final = "review_rule"
# An audit row's labels as a statement that counts audit rows reads them (`served_labels`),
# decided as `_entries` decides them: '' for a subject that carries none, the JSON of `FIELD`
# for an object subject (empty when only a value holds the word), and `null`, which no
# reader is served, for a subject whose labels cannot be read and for the row of a review of
# a per-item decision that carries no item entry (`PER_ITEM_REVIEW`).
LABELS_SQL: Final = (
    f"multiIf(position(subject, '{PER_ITEM_REVIEW}') > 0"
    f" AND JSONExtractRaw(subject, '{PER_ITEM_REVIEW}') NOT IN ('', '\"\"', 'null')"
    f" AND NOT arrayExists(e -> JSONHas(e, '{ITEMS}'), JSONExtractArrayRaw(subject, '{FIELD}')),"
    f" 'null', position(subject, '{FIELD}') = 0, '', JSONType(subject) = 'Object',"
    f" JSONExtractRaw(subject, '{FIELD}'), 'null')"
)
# `LABELS_SQL` for a statement that reads the distinct labels of the rows it counts: 'null'
# for labels that hold an item entry, which `served_labels` serves to no reader either. So
# the reads of per-item decisions, whose labels each name their own item, make one list
# instead of one each.
COUNTED_LABELS_SQL: Final = (
    f"if(arrayExists(e -> JSONHas(e, '{ITEMS}'), JSONExtractArrayRaw({LABELS_SQL})),"
    f" 'null', {LABELS_SQL})"
)
# The rows Loom writes one per document it removed, deferred, purged or rewritten, or
# whose erasure it finished once the hold that kept the document was released. Each names
# its document by `address_hmac` alone and carries no label (`FIELD`), though the document
# may be a copy the reader's label scope leaves out: a source's copy is stored in its
# namespace under its upload's label, which can carry a removal entry. So a reader is
# served them, and counts them, only where its scope of their namespace leaves no row out
# (`whole_namespaces`).
PER_DOCUMENT_EVENTS: Final = (
    "knowledge.document.removed",
    "knowledge.document.deferred",
    "knowledge.document.purged",
    "knowledge.document.rewritten",
    "erasure.hold_wait.finished",
)
# What marks the key of a row of one document (`COUNTED_KEY_SQL`): no label list, which is
# '' or JSON, starts with it.
DOCUMENT_KEY: Final = "namespace:"
# The key a statement that counts audit rows judges a row by (`served_keys`): its labels
# (`COUNTED_LABELS_SQL`), or, for a row of one document (`PER_DOCUMENT_EVENTS`), which
# carries none, DOCUMENT_KEY and the namespace the row is filed under, whose scope decides
# it. Bound with `COUNTED_KEY_PARAMS`.
COUNTED_KEY_SQL: Final = (
    "if(event_type IN {per_document_events:Array(String)},"
    " concat({document_key:String}, namespace),"
    f" {COUNTED_LABELS_SQL})"
)
COUNTED_KEY_PARAMS: Final = {
    "per_document_events": list(PER_DOCUMENT_EVENTS),
    "document_key": DOCUMENT_KEY,
}
# The key of an item of `ITEMS` that names its address, by its keyed hash
# (`decision_mirror.item_hmac`): a hex HMAC-SHA-256.
_ADDRESS: Final = "address_hmac"
_HMAC_HEX: Final = re.compile(r"[0-9a-f]{64}")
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


def unread_entry(namespace: str) -> dict[str, Any]:
    """The label entry of an audit row that stands for rows of `namespace`'s target it could
    not name, since what it records turns on rows it did not read: an entry of the target's
    shadow with no label set, whose columns no label scope admits, as an item entry's, so
    the row is served to no reader."""
    target = naming.target_of(namespace)
    return {"namespace": naming.shadow_of(target), **_COLUMNS}


def unread_labels_sql(namespace: str = "namespace") -> str:
    """As a ClickHouse term over the column `namespace`, the JSON of the fields a row carries
    to be judged by (`held_fields`) when it is to be served to no reader: under `FIELD`, the
    `unread_entry` of its namespace. What an erasure writes over a ledger row's labels that
    name what it erases (`steps_memory`): an empty value would serve the row to every
    reader, as one that carries no labels."""
    mark = "n"
    text = json.dumps({FIELD: [unread_entry(mark)]}, sort_keys=True)
    head, tail = text.split(json.dumps(naming.shadow_of(mark)))
    shadow = (
        f"if({naming.shadow_name_sql(namespace)}, {namespace}, "
        f"concat({namespace}, {sql_string(naming.SHADOW_SUFFIX)}))"
    )
    return f"concat({sql_string(head)}, toJSONString({shadow}), {sql_string(tail)})"


def subject_field(*rows: object, namespace: str = "") -> dict[str, list[dict[str, Any]]]:
    """`{FIELD: [...]}` with the label entry of each labelled row of `rows`, once each, for
    a receipt that names or counts those rows: empty when none is labelled, which keeps the
    labels the request noted of other rows off it (`stored_subject`). `namespace`: the name
    every row is stored under, for rows that do not carry it."""
    labels: list[dict[str, Any]] = []
    for row in rows:
        label = label_of(row, namespace)
        if label is not None and label not in labels:
            labels.append(label)
    return {FIELD: labels}


class NamedItem(NamedTuple):
    """An item an entry of `ITEMS` names, by the per-item decision of `collection`'s
    `mirror` the subject names (`memory_key`) and the keyed hash of the item's address."""

    collection: str
    mirror: str
    memory_key: str
    address_hmac: str


def item_entry(collection: str, mirror: str, address_hmac: str) -> dict[str, Any]:
    """The label entry of the item in `collection`'s `mirror` that a per-item decision is
    read through (`decision_mirror.governing_item`), named by `address_hmac`, the keyed hash
    of its address (`decision_mirror.item_hmac`), for the audit row, filed under
    `collection`, of a read or a review of that decision: an entry of the collection's
    shadow, where a row derived from the item is stored, with no label set and the item
    under `ITEMS`. A reader is served the row only while the decision's own check admits
    it and the decision governs from the item that hash names (`served`). A build that
    does not read `ITEMS` judges the entry by its columns, which no label scope admits, so
    it serves the row to nobody."""
    return {
        "namespace": naming.shadow_of(collection),
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        ITEMS: [{"mirror": mirror, _ADDRESS: address_hmac}],
    }


def per_item_field(
    row: object, collection: str, mirror: str, address_hmac: str
) -> dict[str, list[dict[str, Any]]]:
    """`subject_field(row)` for the audit row, filed under `collection`, of a read or a
    review of `row`, a per-item decision of `collection`'s `mirror` read through the item
    whose address has the keyed hash `address_hmac` (`decision_mirror.item_hmac`): with the
    entry of that item (`item_entry`) beside the row's own label, so that only a reader the
    decision is served to is served the row. With `address_hmac` '', the read of any other
    row: `subject_field(row)` alone."""
    field = subject_field(row)
    if address_hmac:
        field[FIELD].append(item_entry(collection, mirror, address_hmac))
    return field


@contextmanager
def unnoted() -> Iterator[None]:
    """Note no row written inside: the versions a keyed write or delete leaves behind that
    its caller is not answered about, under the other name or hidden from it. No audit row
    of the request names them, so none takes their labels, and a caller's own row of a
    plain key is listed as it would be with no such version. A read wraps its judging of
    rows it serves none of too, such as the heads of the ingestions a search at a past
    time finds under another embedding model (`past_time._left_out`)."""
    token = _unnoted.set(True)
    try:
        yield
    finally:
        _unnoted.reset(token)


def note(row: object, namespace: str = "") -> None:
    """Note `row`'s label for the audit rows of the current request or worker pass that
    name it (`stored_subject`), when the row is labelled (`label_of`): under its org, its
    target and each identifier it carries; inside `request_work.rows_apart`, for each
    request that takes that block's notes. Nothing outside a request, a pass and such a
    block, or inside `unnoted`. A row noted marks the request as one that touched a
    labelled row (`request_work.note_labelled_row`)."""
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
    """`subject` as an audit row of `org` and `namespace` stores it. An object subject
    keeps no `source_resource_id` that cites a document (`_cites_document`), as the
    transport's row of `decision.record` and `memory.move` and the decision miner's would
    from the op's input: a citation names its document by an address, which can be a
    per-item item's and end in an upstream title's words, while the row outlives the item.
    No reader reads the field and no op resolves it, so every such citation is left out.
    One that sets `FIELD` keeps the labels it sets and drops the field when it sets none,
    so the row of an unlabelled write is stored as it was before labels. One that does not
    set it takes the labels the current request noted of the rows of `namespace`'s target
    that it names by a value. Any other subject as given."""
    if not isinstance(subject, dict):
        return subject
    if _cites_document(subject.get(_RESOURCE)):
        subject = {k: v for k, v in subject.items() if k != _RESOURCE}
    if FIELD in subject:
        return subject if subject[FIELD] else {k: v for k, v in subject.items() if k != FIELD}
    mine = noted_labels(org, namespace, subject)
    return {**subject, FIELD: mine} if mine else subject


def with_labels(
    org: str,
    namespace: str,
    subject: dict[str, Any],
    labels: Iterable[Mapping[str, Any] | None],
) -> dict[str, Any]:
    """`subject`, an audit subject of `org` filed under `namespace`, carrying `labels`, the
    entries (`label_of`; None for a row that carries no label) of rows no note of the
    request reaches (a decision named beside its document's address hash, a copy the
    request counts, a decision a pass read without noting it or that
    `loom decisions extract` wrote or changed outside any request), beside those the
    request noted of the rows the subject names (`noted_labels`), once each: the row is
    served only to a reader whose label scope admits every one (`served`). With no entry,
    the subject as given, which takes the noted labels when it is stored
    (`stored_subject`)."""
    field: list[dict[str, Any]] = []
    for label in labels:
        if label is not None and label not in field:
            field.append(dict(label))
    if not field:
        return subject
    for label in noted_labels(org, namespace, subject):
        if label not in field:
            field.append(label)
    return {**subject, FIELD: field}


def held_fields(org: str, namespace: str) -> dict[str, Any] | None:
    """The fields the rows a call leaves under (`org`, `namespace`) carry when it reached
    that namespace through a row its readers may not all read: what
    `request_work.note_access_item` kept for the pair (a per-item decision's key and the
    entry of its item, or an entry no label scope admits until the item's list admits the
    caller), else, where the pair is the namespace of the row the call acts on
    (`request_work.row_namespace`), under `FIELD` the labels the request noted of labelled
    rows of that namespace's target (`note`), or, for a row held in the target's shadow
    alone or by the target with a removal entry, before any is noted
    (`request_work.row_in_shadow`), an entry no reader is served (`unread_entry`). So the
    call's access rows (`namespace.restricted_access`, `namespace.platform_access`) and
    its ledger row there are served only to a reader the row is served to (`served`), and
    those of a call that fails before its read noted the label to none. None for a call
    that reached the pair through no such row."""
    if kept := request_work.access_item(org, namespace):
        return kept
    if request_work.row_namespace() != (org, namespace):
        return None
    noted = request_work.row_labels() or {}
    target = naming.target_of(namespace)
    labels: list[dict[str, Any]] = []
    for (o, t, _), entries in sorted(noted.items(), key=lambda kv: kv[0]):
        for label in entries if (o, t) == (org, target) else ():
            if label not in labels:
                labels.append(label)
    if not labels and request_work.row_in_shadow() == (org, namespace):
        labels.append(unread_entry(namespace))
    return {FIELD: labels} if labels else None


def noted_labels(org: str, namespace: str, subject: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The labels the current request noted (`note`) of the rows of `namespace`'s target in
    `org` that `subject` names by a value, once each: what `stored_subject` gives a subject
    that sets no `FIELD`, for one that sets it with labels of its own besides."""
    noted = request_work.row_labels()
    if not noted:
        return []
    target = naming.target_of(namespace)
    mine: list[dict[str, Any]] = []
    for value in sorted(_named(subject, set())):
        for label in noted.get((org, target, value), ()):
            if label not in mine:
                mine.append(label)
    return mine


class _Entries(NamedTuple):
    """What a stored subject carries of the rows it names: the label entries of its
    labelled rows, and the items the entries of its per-item decisions name
    (`item_entry`)."""

    labels: list[Mapping[str, Any]]
    items: frozenset[NamedItem]


_NO_ENTRIES: Final = _Entries([], frozenset())


def _entries(subject: str) -> _Entries | None:
    """The label entries and items of a stored subject; none for a subject with no label.
    None for one whose labels cannot be read, which no reader is served, for one with an
    item entry that names no decision by its key, and for the row of a review of a
    per-item decision that carries no item entry (`PER_ITEM_REVIEW`), which cannot be
    judged against the item's list."""
    if FIELD not in subject and PER_ITEM_REVIEW not in subject:
        return _NO_ENTRIES
    try:
        parsed = json.loads(subject)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return None if FIELD in subject else _NO_ENTRIES
    entries = parsed.get(FIELD, [])
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("namespace"), str) for entry in entries
    ):
        return None
    key = parsed.get("memory_key")
    labels: list[Mapping[str, Any]] = []
    items: set[NamedItem] = set()
    for entry in entries:
        if ITEMS not in entry:
            labels.append(entry)
            continue
        named = _items(entry[ITEMS])
        if named is None or not (isinstance(key, str) and key):
            return None
        collection = naming.target_of(entry["namespace"])
        items.update(NamedItem(collection, mirror, key, digest) for mirror, digest in named)
    if not items and parsed.get(PER_ITEM_REVIEW) not in (None, ""):
        return None
    return _Entries(labels, frozenset(items))


def _items(entries: Any) -> list[tuple[str, str]] | None:
    """The mirror and address hash of each item an entry's `ITEMS` names; None for none,
    and when one of them names no mirror or no hash."""
    if not isinstance(entries, list) or not entries:
        return None
    items: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        mirror, digest = entry.get("mirror"), entry.get(_ADDRESS)
        if not (
            isinstance(mirror, str)
            and mirror
            and isinstance(digest, str)
            and _HMAC_HEX.fullmatch(digest)
        ):
            return None
        items.append((mirror, digest))
    return items


async def served(org: str, subjects: Sequence[str]) -> list[bool]:
    """For each audit subject of `org` (its JSON as stored), whether the current request is
    served it: the request's label scope of each label's target admits that label, as it
    admits the row (`label_scope.admits`), and the request would be served the per-item
    decision each item entry names through that item (`_items_admitted`, one check for the
    decisions of every subject), whatever the entry's columns. A subject that carries no
    label is served, and one whose labels cannot be read is not, nor the row of a review
    of a per-item decision that carries no item entry (`_entries`). A request with no
    caller reads the plain filter and is served no subject with a label.

    It notes nothing on the request but what the label scopes it takes note, so a reader
    that runs it over rows it then leaves out (a page's look-ahead, rows past its end)
    keeps those notes off the request (`per_item_scope.deciding`,
    `request_work.uncollected`) and notes the subjects it answers once it has them
    (`answered`)."""
    parsed = [_entries(s) for s in subjects]
    targets = sorted(
        {naming.target_of(str(label["namespace"])) for e in parsed if e for label in e.labels}
    )
    scopes = {target: await label_scope.scope(org, [target]) for target in targets}
    items = sorted({item for e in parsed if e for item in e.items})
    admitted = await _items_admitted(org, items) if items else frozenset()
    return [
        e is not None
        and all(
            label_scope.admits(label, scopes[naming.target_of(str(label["namespace"]))])
            for label in e.labels
        )
        and e.items <= admitted
        for e in parsed
    ]


async def served_labels(org: str, labels: Iterable[str]) -> frozenset[str]:
    """Those of `labels`, audit rows' labels of `org` as `LABELS_SQL` reads them, that the
    current request is served (`served`), each judged once: '' always, the others only
    when a row that carries them would be served, so a count of the rows whose labels are
    here counts what the readers that serve audit rows would serve. A label that cannot be
    read is not served, and neither is one that holds an item entry: `served` judges that
    entry by the decision the row's own key names, which the label alone does not carry.
    The judging runs as private work: whether a count read labelled rows adds nothing to
    the answer's `Server-Timing`."""
    judged = sorted({label for label in labels if label})
    if not judged:
        return frozenset({""})
    with private_work():
        shown = await served(org, [_carrying(label) for label in judged])
    return frozenset(["", *(label for label, kept in zip(judged, shown, strict=True) if kept)])


async def served_keys(org: str, keys: Iterable[str]) -> frozenset[str]:
    """Those of `keys`, audit rows' keys of `org` as `COUNTED_KEY_SQL` reads them, that the
    current request is served: a label list as `served_labels` judges it, and the namespace
    of rows of one document (DOCUMENT_KEY) only where the request's label scope leaves no
    row of it out (`whole_namespaces`), as the audit readers serve such rows. Each
    namespace is judged by the scope alone, as private work and unnoted, and the scopes of
    those served are then noted: how many the rows name adds nothing to `Server-Timing`,
    and the scope of a namespace whose rows are not counted notes nothing."""
    keys = set(keys)
    named = {k.removeprefix(DOCUMENT_KEY) for k in keys if k.startswith(DOCUMENT_KEY)}
    shown = await served_labels(org, (k for k in keys if not k.startswith(DOCUMENT_KEY)))
    with private_work():
        whole = await whole_namespaces(org, named, noted=False)
        await whole_namespaces(org, whole)
    return frozenset({*shown, *(DOCUMENT_KEY + namespace for namespace in whole)})


async def whole_namespaces(
    org: str, namespaces: Iterable[str], *, noted: bool = True
) -> frozenset[str]:
    """Those of `namespaces` the current request's label scope leaves no row of out
    (`LabelScope.leaves_out`): one scope a namespace, of the namespace it derives from
    (`naming.target_of`), which the request's memo answers again, as `served` takes one a
    target. A derived shadow is never among them: a scope of its target keeps its rows by
    label set, and which sets it holds is a fact of its rows. What a reader must hold to be
    served an unlabelled audit row that names or counts a namespace's documents, any of
    which may be one the scope leaves out; decided by the scope alone, before any row is
    read, so it depends on no row. None taken for no namespace. With `noted` false, for a
    decision taken before the read that serves no row, each scope is taken unnoted
    (`label_scope.unnoted_scope`): the answer notes the scope of the namespaces whose rows
    it serves when it serves them, taking it again."""
    take = label_scope.scope if noted else label_scope.unnoted_scope
    whole: set[str] = set()
    for namespace in sorted(set(namespaces)):
        scope = await take(org, [naming.target_of(namespace)])
        if not scope.leaves_out(namespace):
            whole.add(namespace)
    return frozenset(whole)


async def answered_labels(org: str, labels: Iterable[str]) -> None:
    """`answered` for the audit rows an answer shows fields of, by their labels as
    `LABELS_SQL` reads them, each served (`served_labels`): so an answer that shows a field
    of a row whose label set its scope reads through items is marked as one that read a
    mirror. Nothing for rows that carry no label."""
    noted = sorted({label for label in labels if label})
    if noted:
        await answered(org, [_carrying(label) for label in noted])


def _carrying(label: str) -> str:
    """A stored subject that carries `label`, as `LABELS_SQL` reads it, and nothing else."""
    return f'{{"{FIELD}": {label}}}'


# Whether the current request is its caller's own read of the collections named under no
# audience, the one read a per-item decision is served to (`source_access.serves_copies`):
# a bot's read under a group audience, which a label's per-item entries admit through its
# bindings, reads no per-item decision, so it is served no audit row of one's read. The
# knowledge plane installs it at boot (`install_copies_check`); without one no such row is
# served.
_copies_check: Callable[[Sequence[str]], bool] | None = None

# For the keys of the per-item decisions of a collection's mirror whose own check admits the
# current request (`decision_mirror.admit`), the keyed hash of the address of the item each
# governs from (`decision_mirror.item_hmac`), the keys' records read together (one
# statement, its keys bound a slice at a time): what an entry's item is compared with. The
# check marks the request as one that read a mirror once it admits a decision, except inside
# a step that decides which rows an answer serves (`audit_pages.decided`,
# `request_work.mirror_marks_unnoted`), where the answer marks the rows it serves
# (`answered`); it admits none outside a request, where no answer can be marked. One that
# could not verify its answer admits none and marks the answer the server's, since a row it
# leaves out may be one the caller is served. The memory plane installs it at boot
# (`install_decision_items`); without one no such row is served.
DecisionItems = Callable[[str, str, str, Sequence[str]], Awaitable[Mapping[str, str]]]
_decision_items: DecisionItems | None = None


def install_copies_check(fn: Callable[[Sequence[str]], bool]) -> None:
    """Set the check of whether a request reads per-item decisions at all."""
    global _copies_check
    _copies_check = fn


def install_decision_items(fn: DecisionItems) -> None:
    """Set the check of which per-item decisions a request is served, and through which
    items."""
    global _decision_items
    _decision_items = fn


async def _items_admitted(org: str, named: Sequence[NamedItem]) -> frozenset[NamedItem]:
    """The items of `named` through which the current request would be served the per-item
    decision each names: the decision's own check admits the request to the decision at its
    key in its mirror now, and the item it governs from has the keyed hash the entry holds
    (`_decision_items`, once for the keys of each mirror), under no wider per-item scope
    than the request's. The empty set for a request that does not serve the per-item rows
    its check admits (`per_item_scope.current`, `label_scope.request_mode`), for one a
    per-item decision of their collections is not read by (`_copies_check`), and outside a
    request, where no answer can be marked (`answered`). The check runs as private work, as
    a per-item decision's check does (`decision_mirror.admit`), so a refusal adds nothing to
    the answer's `Server-Timing`, and notes nothing as served (`request_work.uncollected`):
    a check serves no item, so the run's record takes none from it. The request is marked as
    one that read a mirror once a decision is admitted, except inside a step that decides
    which rows an answer serves (`audit_pages.decided`, `request_work.mirror_marks_unnoted`),
    where the answer marks the rows it serves (`answered`). The empty set, too, with no
    check installed, and none of a mirror whose check failed, each mirror checked apart
    (`_mirror_admitted`). A decision purged or moved out of its mirror, one that governs
    from another item now, and one a read of its collection no longer folds in, are never
    admitted."""
    decisions, copies = _decision_items, _copies_check
    scope = per_item_scope.current()
    if (
        decisions is None
        or copies is None
        or not request_work.bound()
        or scope.items is not Items.ADMITTED
        or label_scope.request_mode() is not Rows.ADMITTED
        or not copies(sorted({i.collection for i in named}))
    ):
        return frozenset()
    keys: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for item in named:
        keys[(item.collection, item.mirror)].add(item.memory_key)
    # As a label's per-item check runs: no read the check makes checks items again.
    checking = replace(scope, checks_rows=True)
    found = {
        group: await _mirror_admitted(org, decisions, checking, group, sorted(held))
        for group, held in sorted(keys.items())
    }
    return frozenset(
        i for i in named if found[(i.collection, i.mirror)].get(i.memory_key) == i.address_hmac
    )


# The request memo (`request_work.memo`) of the platform grants that admitted the checks of
# the per-item decisions of each (org, collection, mirror) the audit filter asked about.
_ADMITTED_BY: Final = "audit_label.decision_platform_access"


async def _mirror_admitted(
    org: str,
    decisions: DecisionItems,
    checking: per_item_scope.PerItemScope,
    group: tuple[str, str],
    keys: list[str],
) -> Mapping[str, str]:
    """`decisions` of the decisions at `keys` in `group`'s (collection, mirror), under the
    per-item scope `checking`: each mirror of a page is checked apart, so one whose check
    fails leaves the rows of the others as they are. None when the check failed; a check
    that could not verify its answer marks the answer the server's itself. The platform
    grants that admitted the check are noted for the call and kept for the request by
    `group` (`_ADMITTED_BY`), so the answer notes them for a row it serves (`answered`)
    though a later check of the same decision reads no grant again."""
    collection, mirror = group
    held: set[tuple[str, str]] = set()
    try:
        with (
            request_work.platform_access_held() as held,
            per_item_scope.bound(checking, carries=False),
            label_scope.per_item_ceiling(Rows.NONE),
            private_work(),
            request_work.uncollected(),
        ):
            return await decisions(org, collection, mirror, keys)
    except Exception as e:  # noqa: BLE001 — a decision no check verified lists its rows to no one
        log.warning("audit item check of org %s failed: %s", log_value(org), error_summary(e))
        return {}
    finally:
        request_work.memo(_ADMITTED_BY).setdefault((org, *group), set()).update(held)
        for pair in sorted(held):
            request_work.note_platform_access(*pair)


async def answered(org: str, subjects: Iterable[str]) -> None:
    """Note on the current request what the audit rows of `org` its answer serves need, by
    their subjects as stored, once those rows are known: the label scope of each target
    their labels name, taken again (the request's memo answers it), so what those scopes
    let in and leave out, and the platform grants that admitted their checks, are noted for
    the answer (`namespace_labels._note_taken`), and not what the scopes of rows the answer
    read past and left out would note; the platform grants that admitted the check of each
    per-item decision a row names (`ITEMS`), as the filter kept them (`_ADMITTED_BY`); and
    the mark of an answer that read a mirror when a row names an item or carries a label
    set its scope reads through items (`LabelScope.per_item`, `LabelScope.own_only`): such
    a row is served only once the item's current list admits the request (`served`), and a
    marked answer carries no store part in its `Server-Timing`."""
    parsed = [e for e in map(_entries, subjects) if e is not None]
    targets = sorted(
        {naming.target_of(str(label["namespace"])) for e in parsed for label in e.labels}
    )
    scopes = {target: await label_scope.scope(org, [target]) for target in targets}
    items = {item for e in parsed for item in e.items}
    admitted_by = request_work.memo(_ADMITTED_BY)
    groups = {(org, i.collection, i.mirror) for i in items}
    for pair in sorted({p for group in groups for p in admitted_by.get(group, ())}):
        request_work.note_platform_access(*pair)
    if items or any(
        _reads_items(label, scopes[naming.target_of(str(label["namespace"]))])
        for e in parsed
        for label in e.labels
    ):
        request_work.mark_mirrored()


def _reads_items(label: Mapping[str, Any], scope: LabelScope) -> bool:
    """Whether `scope` reads the label set of `label` through its items: one of its sets
    that carry items (`LabelScope.per_item`) or read on the reader's own rows alone
    (`LabelScope.own_only`). The set is read as `label_scope.admits` reads it."""
    shadow, label_set = str(label["namespace"]), int(label.get("label_set_id", 0) or 0)
    return label_set in scope.per_item.get(shadow, ()) or label_set in scope.own_only.get(
        shadow, ()
    )


# What starts a write's reference to a document (`derived_from`, `source_resource_id`),
# which may name a per-item item.
_DOCUMENT_REF: Final = "knowledge:"
# The field of an op's input that cites what a write came from (`decision.record`,
# `memory.move`).
_RESOURCE: Final = "source_resource_id"


def _cites_document(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_DOCUMENT_REF)


def without_items(subject: str) -> str:
    """A stored subject without the documents its write cited, for a subject that leaves
    the server in a file no per-item check reads: a `knowledge:` `source_resource_id` and
    each `knowledge:` reference of a `derived_from` list, at its top level and under each
    entry of its `labels`, any of which may name a per-item item (`_without_documents`). A
    row is stored without such a `source_resource_id` (`stored_subject`) and, for a write
    whose label carries per-item items, without such a reference (`labels.audited_refs`);
    a row of another write, and one written by an earlier build, a build N-1 during a
    rolling upgrade among them, may hold them. A subject that names none is returned as
    stored, byte for byte."""
    if _DOCUMENT_REF not in subject:
        return subject
    try:
        parsed = json.loads(subject)
    except ValueError:
        return subject
    if not isinstance(parsed, dict) or (kept := _without_documents(parsed)) is None:
        return subject
    return json.dumps(kept, sort_keys=True, default=str)


def _without_documents(fields: Mapping[str, Any]) -> dict[str, Any] | None:
    """A copy of `fields` without its document references: a `source_resource_id` that is
    a `knowledge:` citation, dropped, and each `knowledge:` reference of a `derived_from`
    list, at its top level and under each entry of its `labels`, a per-item item's
    (`knowledge:<mirror>/<address>`, or `knowledge:<collection>/<served address>` as a
    reader of the collection is served it) among them. Nothing here tells which reference
    reached a per-item item, so every document reference is dropped. None when `fields`
    holds none, which leaves it as given."""
    out: dict[str, Any] | None = None
    cited = fields.get("derived_from")
    if isinstance(cited, list):
        kept = [r for r in cited if not (isinstance(r, str) and r.startswith(_DOCUMENT_REF))]
        if len(kept) != len(cited):
            out = {**fields, "derived_from": kept}
    if _cites_document(fields.get(_RESOURCE)):
        out = {k: v for k, v in (out or fields).items() if k != _RESOURCE}
    entries = fields.get("labels")
    if isinstance(entries, dict):
        changed = {
            name: dropped
            for name, entry in entries.items()
            if isinstance(entry, Mapping) and (dropped := _without_documents(entry)) is not None
        }
        if changed:
            out = {**(out or fields), "labels": {**entries, **changed}}
    return out


def without_labels(subject: str) -> str:
    """A stored subject as a reader is served it: without `FIELD`, which names the shadow a
    row is stored in, the namespaces of its label and the mirror and keyed address hash of
    an item a per-item decision is read through. A subject without the field is returned as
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

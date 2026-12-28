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
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from server.core import label_scope, naming, request_work

# The subject field that holds the labels of the rows an audit row names.
FIELD: Final = "row_labels"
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


def _labels(subject: str) -> list[Mapping[str, Any]] | None:
    """The label entries of a stored subject; [] for a subject with none. None for one
    whose labels cannot be read, which no reader is served."""
    if FIELD not in subject:
        return []
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    labels = parsed.get(FIELD, [])
    if not isinstance(labels, list) or not all(
        isinstance(label, dict) and isinstance(label.get("namespace"), str) for label in labels
    ):
        return None
    return labels


async def served(org: str, subjects: Sequence[str]) -> list[bool]:
    """For each audit subject of `org` (its JSON as stored), whether the current request is
    served it: the request's label scope of each label's target admits that label, as it
    admits the row (`label_scope.admits`). A subject that carries no label is served, and
    one whose labels cannot be read is not. A request with no caller reads the plain filter
    and is served no subject with a label."""
    parsed = [_labels(s) for s in subjects]
    targets = sorted(
        {naming.target_of(str(label["namespace"])) for labels in parsed for label in labels or ()}
    )
    scopes = {target: await label_scope.scope(org, [target]) for target in targets}
    return [
        labels is not None
        and all(
            label_scope.admits(label, scopes[naming.target_of(str(label["namespace"]))])
            for label in labels
        )
        for labels in parsed
    ]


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
    row is stored in and the namespaces of its label. A subject without the field is
    returned as stored, byte for byte."""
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

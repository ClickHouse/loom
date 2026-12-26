"""The query results of an answer that a chart may plot, each named by a digest.

An `insights.query` result is named by its own `sql_digest`, and each `live.query` call
by its own `receipt.digest`, the live plane's digest of the operation, its bound
parameters and the whole result: the value the model read on the result and a citation
names, never one the host computes again. Each query or live part of a composite call is
named by the part's own receipt digest, the one its `cite` marker gives. A
`knowledge.query` result carries no digest, so it alone is named by the host's digest of
its op, arguments, statement, columns and rows, which the model is shown beside the
result. A shape these rules do not cover
gives no receipt, never an error. Pure: the app layer's charts read them
(docs/architecture/assistant.md#charts)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.assistant.domain import composite_parts, live_cites

QUERY_OPS: Final = frozenset({"insights.query", "knowledge.query", "live.query"})
# How a column's values read on an axis.
Kind = Literal["number", "temporal", "text", "other"]
# The statuses of a live call whose rows a chart may plot; `cut_off` rows are cut, so a
# chart over them is refused, with that reason.
LIVE_USABLE: Final = frozenset({"ok", "partial", "cut_off"})

# A reference to a receipt, once bare: the shortest prefix a chart may name it by.
_REF: Final = re.compile(r"[0-9a-f]{12,64}")
_LENGTH_SUFFIX: Final = re.compile(r"/[0-9]+$")
# A date or date-time as ISO 8601 writes it.
_ISO_DATE: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}([T ][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?"
    r"(Z|[+-][0-9]{2}:?[0-9]{2})?)?"
)
# The wrappers a ClickHouse type name may carry around the type that says how it reads.
_WRAPPERS: Final = ("Nullable(", "LowCardinality(")
_CH_KINDS: Final[tuple[tuple[tuple[str, ...], Kind], ...]] = (
    (("Date",), "temporal"),
    (("Int", "UInt", "Float", "Decimal"), "number"),
    (("String", "FixedString", "Enum", "UUID", "IPv"), "text"),
)
_KNOWLEDGE_KINDS: Final[Mapping[str, Kind]] = {
    "number": "number",
    "date": "temporal",
    "datetime": "temporal",
    "string": "text",
}


@dataclass(frozen=True)
class QueryReceipt:
    """One query result a chart may plot: the digest it is named by, as the op returned
    it (a `knowledge.query` result's is the host's, shown as `loom_receipt`), its op, the
    live call's id ('' for the other ops; `<call id>/<part id>` for a composite call's
    part), the digest of the statement it ran, its
    columns, how each reads (`kinds`, one per column) and its rows, each the width of the
    columns. `lower_bound`: a document set or a dataset read was cut, so a count is at
    least the one shown. `rows_cut`: not every row of the result is in `rows`."""

    digest: str
    op: str
    part: str
    statement_digest: str
    columns: tuple[str, ...]
    kinds: tuple[Kind, ...]
    rows: tuple[tuple[Any, ...], ...]
    lower_bound: bool
    rows_cut: bool


def canonical(value: Any) -> bytes:
    """`value` as compact JSON with sorted keys, its text as written: the bytes a digest
    is taken over and values are compared by. A value JSON cannot hold is its text."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode()


def bare(digest: str) -> str:
    """`digest` as the hex a receipt is compared by: lower-cased and stripped, without a
    leading `sha256:` or a trailing `/<length>`."""
    return _LENGTH_SUFFIX.sub("", digest.strip().lower().removeprefix("sha256:"))


def find_receipt(receipts: Sequence[QueryReceipt], ref: str) -> QueryReceipt | None:
    """The one receipt `ref` names: its digest whole, or a prefix of at least 12 hex
    digits, compared bare. None for a shorter or malformed ref, for one no receipt has,
    and for a prefix several receipts share, which is never guessed."""
    ref = bare(ref)
    if not _REF.fullmatch(ref):
        return None
    found = [r for r in receipts if bare(r.digest).startswith(ref)]
    return found[0] if len(found) == 1 else None


def query_receipts(
    op: str, arguments: Mapping[str, Any], result: Mapping[str, Any]
) -> tuple[QueryReceipt, ...]:
    """The receipts of one call of a query op: one for an `insights.query` result that
    carries a `sql_digest` and for a `knowledge.query` result, one per usable call of a
    `live.query` result and per usable query or live part of its composite calls; () for
    any other op and any shape the rules do not cover."""
    read = _READERS.get(op)
    if read is None or not isinstance(result, Mapping):
        return ()
    return read(arguments, result)


def _insights(_arguments: Mapping[str, Any], result: Mapping[str, Any]) -> tuple[QueryReceipt, ...]:
    digest = result.get("sql_digest")
    columns = _named_columns(result.get("columns"))
    if not isinstance(digest, str) or not digest or columns is None:
        return ()
    rows = _rows(result.get("rows"), len(columns))
    if rows is None:
        return ()
    sets = result.get("doc_sets")
    cut_sets = isinstance(sets, list) and any(
        isinstance(s, Mapping) and s.get("truncated") is True for s in sets
    )
    return (
        QueryReceipt(
            digest=digest,
            op="insights.query",
            part="",
            statement_digest=digest,
            columns=tuple(name for name, _ in columns),
            kinds=tuple(_clickhouse_kind(kind) for _, kind in columns),
            rows=rows,
            lower_bound=cut_sets,
            rows_cut=_cut(result),
        ),
    )


def _knowledge(arguments: Mapping[str, Any], result: Mapping[str, Any]) -> tuple[QueryReceipt, ...]:
    table = _knowledge_table(result)
    if table is None:
        return ()
    statement, columns, rows = table
    names = tuple(name for name, _ in columns)
    named = ["knowledge.query", arguments, statement, names, rows]
    return (
        QueryReceipt(
            digest=hashlib.sha256(canonical(named)).hexdigest(),
            op="knowledge.query",
            part="",
            statement_digest=statement,
            columns=names,
            kinds=tuple(_KNOWLEDGE_KINDS.get(kind, "other") for _, kind in columns),
            rows=rows,
            lower_bound=result.get("complete") is False,
            rows_cut=_cut(result),
        ),
    )


def _knowledge_table(
    result: Mapping[str, Any],
) -> tuple[str, list[tuple[str, str]], tuple[tuple[Any, ...], ...]] | None:
    """A `knowledge.query` result's statement digest (of the SQL and the parameters its
    `receipt` holds), its (name, type) columns and its rows; None for any other shape."""
    columns = _named_columns(result.get("columns"))
    receipt = result.get("receipt")
    if columns is None or not isinstance(receipt, Mapping):
        return None
    rows = _rows(result.get("rows"), len(columns))
    if rows is None:
        return None
    ran = {"sql": receipt.get("sql"), "params": receipt.get("params")}
    return "sha256:" + hashlib.sha256(canonical(ran)).hexdigest(), columns, rows


def _live(_arguments: Mapping[str, Any], result: Mapping[str, Any]) -> tuple[QueryReceipt, ...]:
    found = [_live_call(call) for call in live_cites.calls(result)]
    found += [
        _composite_part(call, part)
        for call in composite_parts.composite_calls(result)
        for part in composite_parts.usable_parts(call)
    ]
    return tuple(r for r in found if r is not None)


def _composite_part(call: Mapping[str, Any], part: Mapping[str, Any]) -> QueryReceipt | None:
    """A usable query or live part's receipt, named by the part's own digest: its columns,
    kinds and rows as a `knowledge.query` result's or a live call's are read, a lower
    bound for a `partial` part or a query part whose sets were cut; None for a part of
    another kind, without a digest, or of a shape those rules do not cover."""
    digest = composite_parts.part_digest(part)
    kind, result = part.get("kind"), part["result"]
    if not digest or kind not in composite_parts.ROW_KINDS:
        return None
    named = f"{call.get('id')}/{part.get('id')}"
    partial = part.get("status") == "partial"
    if kind == "query":
        table = _knowledge_table(result)
        if table is None:
            return None
        statement, columns, rows = table
        names = tuple(name for name, _ in columns)
        kinds = tuple(_KNOWLEDGE_KINDS.get(typed, "other") for _, typed in columns)
        lower_bound = partial or result.get("complete") is False
    else:
        live = _live_table(result.get("columns"), result.get("rows"), result.get("constants"))
        if live is None:
            return None
        names, rows = live
        kinds = tuple(_inferred_kind(row[at] for row in rows) for at in range(len(names)))
        ran = result.get("operation_digest") or result.get("statement_digest")
        statement, lower_bound = ran if isinstance(ran, str) else "", partial
    return QueryReceipt(
        digest=digest,
        op="live.query",
        part=named,
        statement_digest=statement,
        columns=names,
        kinds=kinds,
        rows=rows,
        lower_bound=lower_bound,
        rows_cut=_cut(result) or bool(result.get("handle")),
    )


def _live_call(call: Mapping[str, Any]) -> QueryReceipt | None:
    """A live call's receipt: one that answered with a receipt digest and its rows as
    objects or a table; None for a refused call, a csv one and any other shape."""
    digest = live_cites.digest(call)
    if call.get("status") not in LIVE_USABLE or not digest:
        return None
    table = _live_table(call.get("columns"), call.get("rows"), call.get("constants"))
    if table is None:
        return None
    columns, rows = table
    statement = call.get("operation_digest") or call.get("statement_digest")
    part = call.get("id")
    return QueryReceipt(
        digest=digest,
        op="live.query",
        part=part if isinstance(part, str) else "",
        statement_digest=statement if isinstance(statement, str) else "",
        columns=columns,
        kinds=tuple(_inferred_kind(row[at] for row in rows) for at in range(len(columns))),
        rows=rows,
        lower_bound=call.get("status") == "partial",
        rows_cut=_cut(call) or bool(call.get("handle")) or call.get("status") == "cut_off",
    )


def _live_table(
    columns: Any, rows: Any, constants: Any
) -> tuple[tuple[str, ...], tuple[tuple[Any, ...], ...]] | None:
    """A live call's column names and whole rows: `objects` rows read by name, a missing
    key as null; `table` rows with the columns lifted into `constants` put back at their
    places. None for csv text and any other shape."""
    if not isinstance(columns, list) or not isinstance(rows, list):
        return None
    names: list[str] = []
    for column in columns:
        if not isinstance(column, list | tuple) or not column or not isinstance(column[0], str):
            return None
        names.append(column[0])
    if all(isinstance(row, Mapping) for row in rows):
        return tuple(names), tuple(tuple(row.get(n) for n in names) for row in rows)
    lifted = constants if isinstance(constants, Mapping) else {}
    kept = [n for n in names if n not in lifted]
    whole: list[tuple[Any, ...]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(kept):
            return None
        values = iter(row)
        whole.append(tuple(lifted[n] if n in lifted else next(values) for n in names))
    return tuple(names), tuple(whole)


def _named_columns(raw: Any) -> list[tuple[str, str]] | None:
    """`columns` as (name, type) pairs, each `{name, type}`; None when it is not a list of
    them."""
    if not isinstance(raw, list):
        return None
    out: list[tuple[str, str]] = []
    for column in raw:
        if not isinstance(column, Mapping) or not isinstance(name := column.get("name"), str):
            return None
        kind = column.get("type")
        out.append((name, kind if isinstance(kind, str) else ""))
    return out


def _rows(raw: Any, width: int) -> tuple[tuple[Any, ...], ...] | None:
    """`rows` as tuples, each of them a list `width` long; None for any other shape."""
    if not isinstance(raw, list) or not all(isinstance(r, list) and len(r) == width for r in raw):
        return None
    return tuple(tuple(r) for r in raw)


def _cut(result: Mapping[str, Any]) -> bool:
    """Whether a result or a live call says it left rows out: `truncated`, or a `cut`."""
    return result.get("truncated") is True or bool(result.get("cut"))


def _clickhouse_kind(type_name: str) -> Kind:
    name = type_name.strip()
    while wrapper := next((w for w in _WRAPPERS if name.startswith(w)), ""):
        name = name.removeprefix(wrapper).removesuffix(")")
    for prefixes, kind in _CH_KINDS:
        if name.startswith(prefixes):
            return kind
    return "other"


def _inferred_kind(values: Iterable[Any]) -> Kind:
    """How a column of a live call reads, from its values that are not null: numbers,
    ISO 8601 dates, other text, or `other` for a mix or none."""
    present = [v for v in values if v is not None]
    if not present:
        return "other"
    if all(isinstance(v, int | float) and not isinstance(v, bool) for v in present):
        return "number"
    if not all(isinstance(v, str) for v in present):
        return "other"
    return "temporal" if all(_ISO_DATE.fullmatch(v) for v in present) else "text"


_READERS: Final[
    Mapping[str, Callable[[Mapping[str, Any], Mapping[str, Any]], tuple[QueryReceipt, ...]]]
] = {"insights.query": _insights, "knowledge.query": _knowledge, "live.query": _live}


__all__ = [
    "LIVE_USABLE",
    "QUERY_OPS",
    "Kind",
    "QueryReceipt",
    "bare",
    "canonical",
    "find_receipt",
    "query_receipts",
]

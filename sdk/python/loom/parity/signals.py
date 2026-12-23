"""Engineering-signal checks: one recorded Loom read per check, one figure of its answer,
and the baseline's value of that figure on the same recording.

A recording line of kind `check` names a signal (links, facets, persons, exposure, named
reads), the principal whose token reads, a read request (`op` among `CHECK_OPS` and its
`arguments`), an RFC 6901 pointer to the figure in the answer, and the baseline's value.
The replay runs each check after phase 2 and reduces Loom's figure and the baseline's to
one comparison row per check: counts and ratios, and, only with `--show-queries`, the
links by relation, the facet values and the named-read rows one side alone holds, as the
answers hold them. The persons signal writes counts alone, so the names it compares never
reach the report. Signals are reported, never gated: `report.verdict` does not read them.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, cast

from loom import ops
from loom.parity.measures import mean, rounded
from loom.parity.recording import LABEL, RESERVED_LABELS, aware_time, label_of

Signal = Literal["links", "facets", "persons", "exposure", "named_read"]
SIGNALS: Final[tuple[Signal, ...]] = ("links", "facets", "persons", "exposure", "named_read")
# incomplete: the answer was cut, so its figures are reported and never counted as equal.
State = Literal["compared", "incomplete", "error"]
# The reads a check may send: the list is what keeps the replay read-only, whatever the
# token would allow (`tests/unit/test_parity_check_ops.py` holds each to a viewer read).
# `search.query` is not one: it takes no `rerank`, and its legs rerank and expand the query
# by the deployment's defaults, which may call a model.
CHECK_OPS: Final = frozenset(
    {
        "knowledge.get",  # an item's links, an entity's fetch
        "knowledge.search",  # exposure, the hits listed and their links
        "knowledge.query",  # facet aggregates, exposure counts
        "entity.history",  # person matches
        "live.query",  # named reads
    }
)
# Pages of one check's answer read at most, following its `next` call.
CHECK_PAGES_MAX: Final = 10
CHECK_ARGS_MAX_CHARS: Final = 16_384
CHECKS_MAX: Final = 10_000
POINTER_MAX_CHARS: Final = 512
# The `as_of` of a check whose op reads the present: its figures may differ by time.
LIVE: Final = "live"
# Fields a check never carries: the token's org is used, the replay sets the time, and a
# model-backed option would call a model.
_REFUSED: Final = {
    "org": "the token's org is used",
    "known_as_of": "the replay sets known_as_of from recorded_at or --as-of",
    "rerank": "it asks for a model call; the replay calls no model",
    "narrow_spans": "it asks for a model call; the replay calls no model",
}
# Sent on every check whose op takes the field, so no deployment default calls a model.
_NO_MODEL: Final = {"rerank": "none"}
_CHECK_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CODE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")
_POINTER = re.compile(r"(?:/(?:[^~/]|~[01])*)*")
# An RFC 6901 array index: ASCII digits, no leading zero.
_INDEX = re.compile(r"0|[1-9][0-9]*")
# The statuses of a `live.query` call that keep the rows read before the call stopped.
_CALL_CUT: Final = ("partial", "cut_off")
_PERSON_SCHEME: Final = "entity:"
_PERSON_KIND: Final = "person"


class _Absent:
    def __repr__(self) -> str:
        return "ABSENT"


# What `resolve` answers for a path the answer does not hold.
ABSENT: Final = _Absent()


@dataclass(frozen=True, slots=True)
class Figure:
    # RFC 6901 into the answer.
    pointer: str
    # links: the field each listed link is counted by; persons: the field of each listed
    # object that names the person ('' for a list of strings); '' for the others.
    key: str
    # The baseline's value of the figure on the same recording.
    baseline: Any


@dataclass(frozen=True, slots=True)
class RecordedCheck:
    check_id: str
    signal: Signal
    # '' when the line names no principal: the default token reads.
    principal: str
    recorded_at: datetime
    op: str
    arguments: Mapping[str, Any]
    figure: Figure


@dataclass(frozen=True, slots=True)
class SignalRow:
    check_id: str
    signal: Signal
    # The token label the check read under.
    principal: str
    op: str
    # The time sent as known_as_of, or `live` for an op that reads the present.
    as_of: str
    state: State
    figures: Mapping[str, Any]
    # '' unless state is error: the HTTP status and the error code, never a body.
    error: str
    request_ids: tuple[str, ...]


class CheckRefused(Exception):
    """A check's read answered with an error: its row is an error row naming the HTTP
    status, the error code and a reason code, and the other checks still run."""

    def __init__(self, status: int, code: str, reason: str, request_id: str) -> None:
        super().__init__(" ".join(str(p) for p in (status, code, reason) if p))
        self.request_id = request_id


class _FigureError(Exception):
    """A figure the answer does not hold, or holds in a shape its signal cannot read."""


# (op, body, page) -> (answer, request id); raises CheckRefused for an error answer.
CallFn = Callable[[str, dict[str, Any], int], Awaitable[tuple[Mapping[str, Any], str]]]


@functools.cache
def _request_fields(op: str) -> frozenset[str]:
    """The request fields this SDK's op table knows for `op`."""
    body = getattr(ops, ops.OPS[op].body)
    return frozenset(body.__required_keys__ | body.__optional_keys__)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _baseline_fits(signal: Signal, value: object) -> bool:
    if signal in ("links", "facets"):
        return isinstance(value, dict) and all(_is_count(v) for v in value.values())
    if signal == "persons":
        return isinstance(value, list) and all(isinstance(v, str) and v for v in value)
    if signal == "exposure":
        return _is_count(value)
    return isinstance(value, list) and all(isinstance(v, dict) for v in value)


_BASELINE_TYPES: Final = {
    "links": "an object of counts",
    "facets": "an object of counts",
    "persons": "a list of names",
    "exposure": "a count",
    "named_read": "a list of objects",
}


def _arguments(check_id: str, op: str, value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"check {check_id}: request.arguments must be an object")
    for name in value:
        if why := _REFUSED.get(name):
            raise ValueError(f"check {check_id}: arguments hold {name}: {why}")
    known = _request_fields(op)
    if unknown := sorted(n for n in value if n not in known):
        named = ", ".join(n if _CODE.fullmatch(n) else "?" for n in unknown[:3])
        raise ValueError(f"check {check_id}: {named} is not a request field of {op}")
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    if size > CHECK_ARGS_MAX_CHARS:
        raise ValueError(
            f"check {check_id}: arguments have {size} characters; at most {CHECK_ARGS_MAX_CHARS}"
        )
    return value


def _figure(check_id: str, signal: Signal, value: object) -> Figure:
    if not isinstance(value, dict):
        raise ValueError(f"check {check_id}: figure must be an object")
    pointer = value.get("pointer")
    if (
        not isinstance(pointer, str)
        or len(pointer) > POINTER_MAX_CHARS
        or not _POINTER.fullmatch(pointer)
    ):
        raise ValueError(f"check {check_id}: figure.pointer is not an RFC 6901 pointer")
    key = value.get("key", "relation" if signal == "links" else "")
    # A persons figure without a key is a list of names; a links figure always counts by one.
    names_only = signal == "persons" and key == ""
    if signal in ("links", "persons") and not names_only:
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError(f"check {check_id}: figure.key must name a field")
    elif key != "":
        raise ValueError(f"check {check_id}: figure.key applies to links and persons only")
    baseline = value.get("baseline")
    if not _baseline_fits(signal, baseline):
        raise ValueError(
            f"check {check_id}: figure.baseline of {signal} must be {_BASELINE_TYPES[signal]}"
        )
    return Figure(pointer, key, baseline)


def parse_check(obj: Mapping[str, Any]) -> RecordedCheck:
    """One recording line of kind `check`. Raises ValueError naming the field, with a
    length or a code and never a value the line holds: an unknown signal, an op outside
    CHECK_OPS, arguments that hold `org`, `known_as_of`, a model-backed option or a field
    the op does not take, or that are over CHECK_ARGS_MAX_CHARS, a pointer that is not
    RFC 6901, and a baseline whose type does not fit the signal."""
    check_id = obj.get("id")
    if not isinstance(check_id, str) or not _CHECK_ID.fullmatch(check_id):
        raise ValueError("id is missing or malformed")
    signal = obj.get("signal")
    if signal not in SIGNALS:
        named = f" '{signal}'" if isinstance(signal, str) and _CODE.fullmatch(signal) else ""
        raise ValueError(f"check {check_id}: signal{named} is not one of {', '.join(SIGNALS)}")
    principal = obj.get("principal", "")
    if principal != "" and (not isinstance(principal, str) or not LABEL.fullmatch(principal)):
        raise ValueError(f"check {check_id}: principal is malformed")
    if principal in RESERVED_LABELS:
        raise ValueError(f"check {check_id}: principal '{principal}' is a label the tokens keep")
    if (recorded_at := aware_time(obj.get("recorded_at"))) is None:
        raise ValueError(f"check {check_id}: recorded_at must be an ISO 8601 time with an offset")
    request = obj.get("request")
    if not isinstance(request, dict):
        raise ValueError(f"check {check_id}: request must be an object")
    op = request.get("op")
    if not isinstance(op, str) or op not in CHECK_OPS:
        named = op if isinstance(op, str) and _CODE.fullmatch(op) else "the op"
        raise ValueError(
            f"check {check_id}: {named} is not a read the replay runs "
            f"(one of: {', '.join(sorted(CHECK_OPS))})"
        )
    return RecordedCheck(
        check_id=check_id,
        signal=cast(Signal, signal),
        principal=principal,
        recorded_at=recorded_at,
        op=op,
        arguments=_arguments(check_id, op, request.get("arguments", {})),
        figure=_figure(check_id, cast(Signal, signal), obj.get("figure")),
    )


def served_fields(answer: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """Each op's request fields as `ops.capabilities` lists them."""
    served: dict[str, frozenset[str]] = {}
    for entry in answer.get("ops") or ():
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            fields = entry.get("request_fields") or ()
            served[entry["name"]] = frozenset(f for f in fields if isinstance(f, str))
    return served


def _tokens(pointer: str) -> list[str]:
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer.split("/")[1:]]


def _step(node: Any, token: str) -> Any:
    if isinstance(node, dict):
        return node.get(token, ABSENT)
    if isinstance(node, list) and _INDEX.fullmatch(token):
        i = int(token)
        return node[i] if i < len(node) else ABSENT
    return ABSENT


def _path(answer: Any, pointer: str) -> list[Any]:
    """The answer and each value on the way to `pointer`, the last ABSENT for a path it
    does not hold."""
    path = [answer]
    for token in _tokens(pointer):
        path.append(_step(path[-1], token))
        if path[-1] is ABSENT:
            break
    return path


def resolve(answer: Any, pointer: str) -> Any:
    """The value at `pointer` (RFC 6901) in `answer`; ABSENT for a path it does not
    hold."""
    return _path(answer, pointer)[-1]


def _call(op: str, answer: Mapping[str, Any], pointer: str) -> Mapping[str, Any]:
    """The `live.query` call a figure is read from (`/calls/<i>/...`); empty for any
    other figure."""
    tokens = _tokens(pointer)
    if op != "live.query" or len(tokens) < 2 or tokens[0] != "calls":
        return {}
    call = _step(answer.get("calls"), tokens[1])
    return call if isinstance(call, dict) else {}


def _unanswered(op: str, answer: Mapping[str, Any], pointer: str, value: Any) -> str:
    """The status and reason of the `live.query` call the figure is read from, when the
    call holds no figure: any status but `ok`, `partial` and `cut_off`, which keep the
    rows read, or `partial` or `cut_off` with nothing at the pointer. '' otherwise."""
    call = _call(op, answer, pointer)
    status = call.get("status")
    held = value is not None and value is not ABSENT
    if not isinstance(status, str) or status == "ok" or (status in _CALL_CUT and held):
        return ""
    said = [w for w in (status, call.get("reason")) if isinstance(w, str) and _CODE.fullmatch(w)]
    return " ".join(["call", *said])


def _cut(op: str, answer: Mapping[str, Any], pointer: str) -> bool:
    """Whether the answer says it holds part of the figure: the op's coverage block not
    complete (`history_coverage` on `knowledge.get`), a `knowledge.query` result not
    complete, a cursor to a further page, `truncated` on the answer or on any object on
    the path to the figure, or a `live.query` call that stopped before its end."""
    timed = ops.PAST_TIME_OPS.get(op)
    coverage = answer.get(timed[1] if timed else "coverage")
    if isinstance(coverage, dict) and coverage.get("complete") is False:
        return True
    if op == "knowledge.query" and answer.get("complete") is False:
        return True
    if answer.get("next_cursor") or _call(op, answer, pointer).get("status") in _CALL_CUT:
        return True
    return any(isinstance(n, dict) and n.get("truncated") is True for n in _path(answer, pointer))


def _merged(values: Sequence[Any]) -> Any:
    """The figure over every page read: lists concatenated, counts summed."""
    if len(values) == 1:
        return values[0]
    if all(isinstance(v, list) for v in values):
        return [item for v in values for item in v]
    if all(_is_count(v) for v in values):
        return sum(values)
    raise _FigureError("figure_malformed")


def _counted_by(value: Any, key: str) -> Counter[str]:
    if not isinstance(value, list):
        raise _FigureError("figure_malformed")
    counts: Counter[str] = Counter()
    for item in value:
        named = item.get(key) if isinstance(item, dict) else None
        if not isinstance(named, str):
            raise _FigureError("figure_malformed")
        counts[named] += 1
    return counts


def _value_counts(value: Any) -> dict[str, int]:
    """Facet counts: an object of value -> count, or an aggregate's [value, count] rows."""
    if isinstance(value, dict):
        pairs: Iterable[Any] = value.items()
    elif isinstance(value, list):
        pairs = value
    else:
        raise _FigureError("figure_malformed")
    counts: dict[str, int] = {}
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2 or not _is_count(pair[1]):
            raise _FigureError("figure_malformed")
        name = pair[0] if isinstance(pair[0], str) else json.dumps(pair[0])
        counts[name] = counts.get(name, 0) + pair[1]
    return counts


def person(name: str) -> str:
    """A person address or principal as one person: `entity:person/<key>`, the key
    trimmed and case-folded as the server folds a person's key, so two spellings of one
    person count once. Another entity's address is kept as given, trimmed."""
    text = name.strip()
    if text[: len(_PERSON_SCHEME)].lower() == _PERSON_SCHEME:
        kind, sep, key = text[len(_PERSON_SCHEME) :].partition("/")
        if not sep or kind.lower() != _PERSON_KIND:
            return text
        text = key.strip()
    return f"{_PERSON_SCHEME}{_PERSON_KIND}/{text.casefold()}"


def _numbers(value: Any) -> Any:
    """`value` with every whole float written as an integer: one JSON number, one form."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_numbers(v) for v in value]
    return value


def canonical_row(row: Any) -> str:
    """A row as canonical JSON: keys sorted, numbers in one form."""
    return json.dumps(_numbers(row), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(rows: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()


def _ratio(part: int, whole: int) -> float | None:
    return rounded(part / whole) if whole else None


def _links(value: Any, figure: Figure, detail: bool) -> dict[str, Any]:
    loom, baseline = _counted_by(value, figure.key), figure.baseline
    by_relation = {
        r: {"loom": loom[r], "baseline": baseline.get(r, 0), "delta": loom[r] - baseline.get(r, 0)}
        for r in sorted(set(loom) | set(baseline))
    }
    equal = sum(1 for r in by_relation.values() if r["delta"] == 0)
    figures: dict[str, Any] = {
        "relations": len(by_relation),
        "relations_equal": equal,
        "by_relation": by_relation,
    }
    if detail:
        # Loom's links of each relation, as the answer lists them: the baseline gave counts.
        listed: dict[str, list[Any]] = {r: [] for r in sorted(loom)}
        for item in value:
            listed[item[figure.key]].append(item)
        figures["detail"] = listed
    return figures


def _facets(value: Any, figure: Figure, detail: bool) -> dict[str, Any]:
    loom, baseline = _value_counts(value), figure.baseline
    names = set(loom) | set(baseline)
    least = sum(min(loom.get(v, 0), baseline.get(v, 0)) for v in names)
    most = sum(max(loom.get(v, 0), baseline.get(v, 0)) for v in names)
    held, wanted = {v for v, n in loom.items() if n}, {v for v, n in baseline.items() if n}
    figures: dict[str, Any] = {
        # Two empty sets of counts agree.
        "agreement": rounded(least / most) if most else 1.0,
        "values_only_loom": len(held - wanted),
        "values_only_baseline": len(wanted - held),
    }
    if detail:
        figures["detail"] = {"loom": dict(sorted(loom.items())), "baseline": baseline}
    return figures


def _persons(value: Any, figure: Figure, detail: bool) -> dict[str, Any]:
    if not isinstance(value, list):
        raise _FigureError("figure_malformed")
    if figure.key:
        value = [item.get(figure.key) if isinstance(item, dict) else None for item in value]
    if not all(isinstance(n, str) and n.strip() for n in value):
        raise _FigureError("figure_malformed")
    names: list[str] = value
    loom, baseline = {person(n) for n in names}, {person(n) for n in figure.baseline}
    matched = len(loom & baseline)
    return {
        "matched": matched,
        "loom_only": len(loom - baseline),
        "baseline_only": len(baseline - loom),
        "precision": _ratio(matched, len(loom)),
        "recall": _ratio(matched, len(baseline)),
    }


def _exposure(value: Any, figure: Figure, detail: bool) -> dict[str, Any]:
    if isinstance(value, list):
        value = len(value)
    if not _is_count(value):
        raise _FigureError("figure_malformed")
    baseline = figure.baseline
    return {
        "loom": value,
        "baseline": baseline,
        "delta": value - baseline,
        "ratio": _ratio(value, baseline),
    }


def _named_read(value: Any, figure: Figure, detail: bool) -> dict[str, Any]:
    if not isinstance(value, list):
        raise _FigureError("figure_malformed")
    loom = Counter(canonical_row(r) for r in value)
    baseline = Counter(canonical_row(r) for r in figure.baseline)
    only_loom, only_baseline = loom - baseline, baseline - loom
    figures: dict[str, Any] = {
        "equivalent": loom == baseline,
        "loom_rows": loom.total(),
        "baseline_rows": baseline.total(),
        "loom_only_rows": only_loom.total(),
        "baseline_only_rows": only_baseline.total(),
        "digest_loom": _digest(loom.elements()),
        "digest_baseline": _digest(baseline.elements()),
    }
    if detail:
        figures["detail"] = {
            "loom_only": [json.loads(r) for r in sorted(only_loom.elements())],
            "baseline_only": [json.loads(r) for r in sorted(only_baseline.elements())],
        }
    return figures


_REDUCE: Final[dict[Signal, Callable[[Any, Figure, bool], dict[str, Any]]]] = {
    "links": _links,
    "facets": _facets,
    "persons": _persons,
    "exposure": _exposure,
    "named_read": _named_read,
}


async def run_check(
    call: CallFn,
    served: Mapping[str, frozenset[str]],
    check: RecordedCheck,
    when: str,
    *,
    detail: bool = False,
) -> SignalRow:
    """Read the check's figure and compare it with the baseline's. `known_as_of` is
    `when` on an op whose served fields (`served_fields`) list it; any other op reads the
    present and the row says `live`. Each `next` call of the same op is followed, up to
    CHECK_PAGES_MAX pages in all. A `live.query` call that answered no rows is an error
    row naming its status and reason. `detail` adds the links by relation, the facet
    values and the named-read rows one side alone holds (`--show-queries`)."""
    timed = "known_as_of" in served.get(check.op, ())
    fixed = {k: v for k, v in _NO_MODEL.items() if k in _request_fields(check.op)}
    if timed:
        fixed["known_as_of"] = when
    body = {**check.arguments, **fixed}
    answers: list[Mapping[str, Any]] = []
    ids: list[str] = []

    def row(state: State, figures: Mapping[str, Any], error: str) -> SignalRow:
        return SignalRow(
            check_id=check.check_id,
            signal=check.signal,
            principal=label_of(check),
            op=check.op,
            as_of=when if timed else LIVE,
            state=state,
            figures=figures,
            error=error,
            request_ids=tuple(ids),
        )

    try:
        while True:
            answer, rid = await call(check.op, body, len(answers))
            answers.append(answer)
            ids.append(rid)
            nxt = answer.get("next")
            if (
                len(answers) == CHECK_PAGES_MAX
                or not isinstance(nxt, dict)
                or nxt.get("op") != check.op
                or not isinstance(nxt.get("arguments"), dict)
            ):
                break
            body = {**nxt["arguments"], **fixed}
    except CheckRefused as e:
        ids.append(e.request_id)
        return row("error", {}, str(e))
    pointer = check.figure.pointer
    values = [resolve(a, pointer) for a in answers]
    for answer, value in zip(answers, values, strict=True):
        if said := _unanswered(check.op, answer, pointer, value):
            return row("error", {}, said)
    try:
        if any(v is ABSENT for v in values):
            raise _FigureError("figure_missing")
        figures = _REDUCE[check.signal](_merged(values), check.figure, detail)
    except _FigureError as e:
        return row("error", {}, str(e))
    cut = answers[-1].get("next") is not None or any(_cut(check.op, a, pointer) for a in answers)
    return row("incomplete" if cut else "compared", figures, "")


def _headline(signal: Signal, rows: Sequence[SignalRow]) -> dict[str, Any]:
    """The signal's headline over its compared rows: an incomplete row never counts as
    equal."""
    f = [r.figures for r in rows]
    if signal == "links":
        return {
            "relations_equal": sum(x["relations_equal"] for x in f),
            "relations": sum(x["relations"] for x in f),
        }
    if signal == "facets":
        return {"agreement": rounded(mean(x["agreement"] for x in f))}
    if signal == "persons":
        matched = sum(x["matched"] for x in f)
        return {
            "precision": _ratio(matched, matched + sum(x["loom_only"] for x in f)),
            "recall": _ratio(matched, matched + sum(x["baseline_only"] for x in f)),
        }
    if signal == "exposure":
        return {"equal": sum(1 for x in f if x["delta"] == 0)}
    return {"equivalent": sum(1 for x in f if x["equivalent"])}


def summary(rows: Sequence[SignalRow]) -> dict[str, dict[str, Any]]:
    """Per signal with a row: its checks, compared, incomplete and error rows, and its
    headline."""
    out: dict[str, dict[str, Any]] = {}
    for signal in SIGNALS:
        mine = [r for r in rows if r.signal == signal]
        if not mine:
            continue
        compared = [r for r in mine if r.state == "compared"]
        out[signal] = {
            "checks": len(mine),
            "compared": len(compared),
            "incomplete": sum(1 for r in mine if r.state == "incomplete"),
            "errors": sum(1 for r in mine if r.state == "error"),
            **_headline(signal, compared),
        }
    return out


def headline(row: SignalRow) -> str:
    """One row's figures in a few words, for the Markdown report: counts and ratios only."""
    if row.state == "error":
        return row.error
    f = row.figures
    if row.signal == "links":
        return f"relations equal {f['relations_equal']} of {f['relations']}"
    if row.signal == "facets":
        return (
            f"agreement {f['agreement']}; values only in Loom {f['values_only_loom']}, "
            f"only in the baseline {f['values_only_baseline']}"
        )
    if row.signal == "persons":
        return (
            f"matched {f['matched']}, only in Loom {f['loom_only']}, only in the baseline "
            f"{f['baseline_only']}; precision {f['precision']}, recall {f['recall']}"
        )
    if row.signal == "exposure":
        return f"Loom {f['loom']}, baseline {f['baseline']}, delta {f['delta']}"
    said = "equivalent" if f["equivalent"] else "not equivalent"
    return (
        f"{said}; rows in Loom {f['loom_rows']}, in the baseline {f['baseline_rows']}; only in "
        f"Loom {f['loom_only_rows']}, only in the baseline {f['baseline_only_rows']}"
    )

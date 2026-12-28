"""The public decision stratum: how well decision mining finds, attributes and links decisions,
per origin, against gold decisions matched by quote position.

  check          the gold set's structural checks and provenance; free, no server
  run            mines the stratum's meeting and document items on a live server and scores
                 them; dry (prints the plan and calls nothing) unless --paid with
                 --max-spend-usd
  gate           each origin's state from a run's results.json; --write commits the result,
                 the page and the released default origins (server/core/decision_origins.py)
  release-check  the committed result against the dataset and the released default origins
  --write-doc / --check-doc
                 docs/benchmarks/decision-strata.md from the committed result

No model grades: a mined decision matches a gold decision when one of its quotes lies in one
of the gold decision's support spans (server/knowledge/domain/decision_strata.py). The run
uploads each meeting and document item as a file and places each served quote by its text
in the bench's own copy of its item, laid out as the server lays out that file, never by the
served turn id, since a server turn is a run of one speaker. The server mines a chat, email
or issue thread under its origin only when a source of that kind reads it from its
upstream, and takes no pushed thread record, so a run loads none. A run cut by its timeout,
its spend cap, or a failed ingest or request is broken and scores nothing, so a cut never
reads as low recall. So is a run whose server serves a decision under an origin the run did
not load or other than the origin of the item it was mined from: precision counts under the
served origin.

Run as `PYTHONPATH=$PWD .venv/bin/python bench/decision_strata.py <command>`.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import functools
import hashlib
import html
import json
import os
import re
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol, cast, get_args

import httpx

from bench._gate import GoldProvenance
from bench._http import apost, apost_json
from bench.bench_namespaces import erase_on_exit, register_bench_namespace, remember_bench_namespace
from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain.transcripts import Entry, layout_transcript

ROOT = Path(__file__).resolve().parents[1]
# The public decision stratum; bench/fixtures/decision_strata/ is the small example set the
# unit tests run.
DATASET = ROOT / "bench" / "datasets" / "decision_strata"
PROVENANCE = ("unverified", *get_args(GoldProvenance))
BY_MAX = 128  # characters of a verifier's pseudonymous key
VERIFIED_MINIMUM = 100  # person-verified gold decisions an origin needs before it can pass
POLL_S = 30
# The review queue lists a decision and reads the same this long before the uploads count as
# mined: the server serves no mining state of uploads, so the wait outlasts the mining
# worker's period.
SETTLE_S = 600
ATTEMPTS = 3  # requests per call, the first and two after a 5xx
# A basis the server sets when nobody stated the value: the writer named itself, or a person
# asserted it with no evidence. Read as not stated.
UNSTATED_BASES = frozenset({"self", "asserted"})
# The wait's clock and sleep, a seam a test replaces with a manual clock.
_clock = time.monotonic
_sleep = asyncio.sleep
_RELEASED_LINE = re.compile(
    r"^(RELEASED_DEFAULT_ORIGINS: Final\[tuple\[str, \.\.\.\]\] = )(.*)$", re.M
)
_ITEM_KEYS = frozenset(
    {"id", "origin", "set", "title", "said_at", "licence", "attribution", "turns", "text"}
)
_TURN_KEYS = frozenset({"speaker", "at", "text"})
_SPDX = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]*")  # an SPDX licence id, such as CC-BY-4.0
NAMES = {
    "decision_precision": "decision precision",
    "decision_recall": "decision recall",
    "maker_precision": "decision-maker precision",
    "owner_precision": "owner precision",
    "owner_recall": "owner recall",
    "due_precision": "due precision",
    "lineage_precision": "lineage precision",
    "lineage_recall": "lineage recall",
}


@dataclass(frozen=True)
class Paths:
    """The committed files `gate --write`, `release-check` and the page read and write."""

    result: Path = ROOT / "docs" / "benchmarks" / "decision-strata.json"
    page: Path = ROOT / "docs" / "benchmarks" / "decision-strata.md"
    origins: Path = ROOT / "server" / "core" / "decision_origins.py"


class InputError(ValueError):
    """A dataset or results file that is missing or malformed: exit 1."""


class RunRefused(Exception):
    """A paid run refused before it loads any item, so before mining spends: exit 2."""


class ReleasedLineError(Exception):
    """server/core/decision_origins.py does not hold its RELEASED_DEFAULT_ORIGINS line exactly
    once, as a tuple literal of stratum origins, so `gate` and `release-check` can neither
    read nor rewrite it: exit 2."""


class Broken(Exception):
    """A run cut by its timeout, its spend cap, a failed ingest or a failed request, or one
    whose server serves a decision under another origin than its item's: it scores nothing.
    `detail` says what failed; it may name the host, so no result holds it."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


# --- the dataset ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Turn:
    speaker: str
    at: str
    text: str


@dataclass(frozen=True, slots=True)
class DatasetItem:
    id: str
    origin: ds.Origin
    set_id: str
    title: str
    said_at: str
    licence: str  # synthetic, or an SPDX id with an attribution
    turns: tuple[Turn, ...] = ()
    text: str = ""  # a document's text; a turn item has none
    attribution: str = ""

    def item(self) -> ds.Item:
        chars = tuple(len(t.text) for t in self.turns) if self.turns else (len(self.text),)
        return ds.Item(self.id, self.origin, self.set_id, "", chars, bool(self.turns))


@dataclass(frozen=True, slots=True)
class Dataset:
    items: dict[str, DatasetItem]
    gold: tuple[ds.GoldDecision, ...]
    provenance: dict[str, str]  # gold ref -> unverified | person_written | person_verified
    by: dict[str, str]  # gold ref -> the verifier's pseudonymous key
    version: str

    def strata_items(self) -> dict[str, ds.Item]:
        return {item_id: it.item() for item_id, it in self.items.items()}

    def scored(self, origins: Sequence[str]) -> tuple[dict[str, ds.Item], list[str]]:
        """What a run on `origins` scores against the whole gold set: their items, and the
        refs of the gold no person verified, which counts neither way. Gold on another
        origin's items counts nowhere and still joins its `same_as` group."""
        items = {i: it.item() for i, it in self.items.items() if it.origin in origins}
        return items, [r for r, p in self.provenance.items() if p != "person_verified"]

    def of_origin(self, origin: str) -> list[DatasetItem]:
        """An origin's items in said-time order."""
        return sorted(
            (it for it in self.items.values() if it.origin == origin),
            key=lambda it: datetime.fromisoformat(it.said_at),
        )

    def gold_counts(self, origin: str) -> tuple[int, int]:
        """(gold decisions, person-verified gold decisions) of an origin."""
        refs = [
            g.ref for g in self.gold if g.item in self.items and self.items[g.item].origin == origin
        ]
        return len(refs), sum(self.provenance.get(r) == "person_verified" for r in refs)


def _text(obj: Mapping[str, Any], key: str, *, empty: bool = False) -> str:
    value = obj.get(key, "" if empty else None)
    if not isinstance(value, str) or (not empty and not value):
        raise ValueError(f"{key}: needs {'a' if empty else 'a non-empty'} string")
    return value


def _instant(obj: Mapping[str, Any], key: str) -> str:
    value = _text(obj, key)
    try:
        valid = value.endswith("Z") and bool(datetime.fromisoformat(value))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{key}: needs an ISO-8601 time ending in Z")
    return value


def _turn(obj: Any, i: int) -> Turn:
    if not isinstance(obj, Mapping):
        raise ValueError(f"turns[{i}]: needs an object of speaker, at and text")
    try:
        ds.no_unknown(obj, _TURN_KEYS)
        return Turn(_text(obj, "speaker"), _instant(obj, "at"), _text(obj, "text"))
    except ValueError as e:
        raise ValueError(f"turns[{i}].{e}") from None


def _licence(obj: Mapping[str, Any]) -> tuple[str, str]:
    """(licence, attribution): `synthetic`, or an SPDX id with the attribution it asks for."""
    licence, attribution = _text(obj, "licence"), _text(obj, "attribution", empty=True)
    if licence != "synthetic" and not _SPDX.fullmatch(licence):
        raise ValueError("licence: needs synthetic or an SPDX licence id")
    if licence != "synthetic" and not attribution:
        raise ValueError(f"attribution: licence {licence} needs an attribution")
    return licence, attribution


def _voiced(turns: Sequence[Turn]) -> None:
    """Meeting speakers a WebVTT voice tag carries as they are: the server reads `<v Name>` up
    to its first `>`, at most 80 characters with whitespace collapsed, and unescapes nothing,
    so a name holds no angle bracket."""
    for i, turn in enumerate(turns):
        name = turn.speaker
        if len(name) > 80 or "<" in name or ">" in name or name != " ".join(name.split()):
            raise ValueError(
                f"turns[{i}].speaker: a meeting speaker needs at most 80 characters,"
                " single spaces and no < or >"
            )


def _in_order(turns: Sequence[Turn]) -> None:
    """Turns said in time order: a meeting's cues are timed from its first turn."""
    for i, (before, turn) in enumerate(pairwise(turns), 1):
        if datetime.fromisoformat(turn.at) < datetime.fromisoformat(before.at):
            raise ValueError(f"turns[{i}].at: needs a time no earlier than turns[{i - 1}].at")


def item_from_json(obj: Mapping[str, Any]) -> DatasetItem:
    """One line of items.jsonl: a document has `text` and no turns, every other origin turns
    in time order, a meeting's speakers as its WebVTT voice tags carry them. The id follows a
    gold ref's pattern, so a served address maps back to it."""
    ds.no_unknown(obj, _ITEM_KEYS)
    item_id = _text(obj, "id")
    if not ds.REF.fullmatch(item_id):
        raise ValueError("id: needs 1 to 40 of a-z, 0-9, _ and -")
    origin = obj.get("origin")
    if origin not in STRATUM_ORIGINS:
        raise ValueError(f"origin: needs one of {', '.join(STRATUM_ORIGINS)}")
    origin = cast(ds.Origin, origin)
    raw_turns = obj.get("turns", [])
    if origin == "document" and ("turns" in obj or not obj.get("text")):
        raise ValueError("text: a document item needs a text and no turns")
    if origin != "document" and ("text" in obj or not isinstance(raw_turns, list) or not raw_turns):
        raise ValueError("turns: a turn item needs turns and no text")
    licence, attribution = _licence(obj)
    turns = tuple(_turn(t, i) for i, t in enumerate(raw_turns))
    if origin == "meeting":
        _voiced(turns)
    _in_order(turns)
    return DatasetItem(
        id=item_id,
        origin=origin,
        set_id=_text(obj, "set", empty=True),
        title=_text(obj, "title", empty=True),
        said_at=_instant(obj, "said_at"),
        licence=licence,
        turns=turns,
        text=_text(obj, "text", empty=True),
        attribution=attribution,
    )


def _lines(path: Path) -> list[tuple[int, Any]]:
    try:
        raw = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise InputError(f"{path.name}: {e.strerror}") from None
    out = []
    for n, line in enumerate(raw, 1):
        if line.strip():
            try:
                out.append((n, json.loads(line)))
            except json.JSONDecodeError as e:
                raise InputError(f"{path.name}:{n}: not JSON ({e.msg})") from None
    return out


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def gold_version(directory: Path) -> str:
    """The SHA-256 of the canonical lines of items.jsonl and gold.jsonl, sorted together."""
    lines = sorted(
        _canonical(obj)
        for name in ("items.jsonl", "gold.jsonl")
        for _, obj in _lines(directory / name)
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _gold_line(obj: Any) -> tuple[ds.GoldDecision, str, str]:
    if not isinstance(obj, dict):
        raise ValueError("gold: needs an object")
    fields = dict(obj)
    provenance, by = fields.pop("provenance", None), fields.pop("by", "")
    if provenance not in PROVENANCE:
        raise ValueError(f"provenance: needs one of {', '.join(PROVENANCE)}")
    if not isinstance(by, str) or len(by) > BY_MAX:
        raise ValueError(f"by: needs a key of at most {BY_MAX} characters")
    return ds.gold_from_json(fields), provenance, by


def load_dataset(directory: Path) -> Dataset:
    """items.jsonl and gold.jsonl; InputError("<file>:<line>: <field>: <problem>")."""
    items: dict[str, DatasetItem] = {}
    for n, obj in _lines(directory / "items.jsonl"):
        try:
            if not isinstance(obj, dict):
                raise ValueError("item: needs an object")
            it = item_from_json(obj)
        except ValueError as e:
            raise InputError(f"items.jsonl:{n}: {e}") from None
        if it.id in items:
            raise InputError(f"items.jsonl:{n}: id: {it.id} is on an earlier line")
        items[it.id] = it
    gold: list[ds.GoldDecision] = []
    provenance: dict[str, str] = {}
    by: dict[str, str] = {}
    for n, obj in _lines(directory / "gold.jsonl"):
        try:
            g, provenance_of, by_key = _gold_line(obj)
        except ValueError as e:
            raise InputError(f"gold.jsonl:{n}: {e}") from None
        gold.append(g)
        provenance[g.ref], by[g.ref] = provenance_of, by_key
    return Dataset(items, tuple(gold), provenance, by, gold_version(directory))


def check_lines(data: Dataset, minimum: int = 0, *, scored: bool = False) -> list[str]:
    """`check_gold`'s lines, with `minimum` the coverage of every stratum origin by every
    gold decision; then each gold decision people stand behind with no `by` key; then, with
    `scored`, each origin a run loads (`LOADERS`) short of what a run needs there to pass,
    counted as it scores (`Dataset.scored`): `VERIFIED_MINIMUM` person-verified gold
    decisions, and owners and item pairs enough to measure both recall figures."""
    lines = ds.check_gold(data.strata_items(), data.gold, minimum=minimum)
    lines += [
        f"gold {g.ref}: provenance {data.provenance[g.ref]} needs a by key"
        for g in data.gold
        if data.provenance[g.ref] != "unverified" and not data.by.get(g.ref)
    ]
    if scored:
        items, unchecked = data.scored(tuple(LOADERS))
        lines += ds.origin_problems(
            items,
            data.gold,
            origins=tuple(LOADERS),
            minimum=VERIFIED_MINIMUM,
            unchecked=unchecked,
            what="person-verified gold decisions",
        )
    return lines


# --- placing served quotes ------------------------------------------------------------------


# A stretch of an item's text as the server lays it out: (turn, text, the offset of its first
# character in the turn's text, or -1 for text the server writes around the turns, such as a
# speaker label or the space that joins one speaker's turns).
Piece = tuple[int, str, int]


def _cues(item: DatasetItem) -> list[Entry]:
    """A meeting's turns as transcript cues, timed from the first turn: each ends where the
    next starts (the last after 5 s) and lasts at least 1 s."""
    first = datetime.fromisoformat(item.turns[0].at)
    offsets = [(datetime.fromisoformat(t.at) - first).total_seconds() for t in item.turns]
    ends = [*offsets[1:], offsets[-1] + 5]
    return [
        Entry(start, max(end, start + 1), t.speaker, t.text)
        for t, start, end in zip(item.turns, offsets, ends, strict=True)
    ]


def _transcript_pieces(item: DatasetItem) -> list[Piece]:
    """A meeting as the server lays out the transcript the run uploads
    (`layout_transcript`): a paragraph per run of one speaker, its label once and its turns
    joined by one space. Section headings repeat a section's first words, so they are left
    out of the search."""
    layout = layout_transcript(_cues(item))
    pieces: list[Piece] = []
    for start, _, _, _, _, entries in layout.runs:
        at = start
        pieces.append((entries[0] + 1, "\n", -1))
        for i in entries:
            begin, end = layout.entry_spans[i]
            pieces += [(i + 1, layout.text[at:begin], -1), (i + 1, item.turns[i].text, 0)]
            at = end
    return pieces


def server_pieces(item: DatasetItem) -> list[Piece]:
    """The item's text as the server lays out the file the run uploads: a meeting's
    transcript, a document's text as it is. A run uploads no other origin's items, so they
    have none."""
    if item.origin == "meeting":
        return _transcript_pieces(item)
    return [(0, item.text, 0)] if item.origin == "document" else []


@functools.cache
def _searchable(item: DatasetItem) -> tuple[str, tuple[tuple[int, int], ...]]:
    """`server_pieces` with each run of whitespace one space, and for each character its
    (turn, offset in the turn's text), the offset -1 in text the server writes around the
    turns."""
    chars: list[str] = []
    where: list[tuple[int, int]] = []
    space = True  # drops leading whitespace
    for n, part, base in server_pieces(item):
        for i, c in enumerate(part):
            if c.isspace():
                if space:
                    continue
                c, space = " ", True
            else:
                space = False
            chars.append(c)
            where.append((n, -1 if base < 0 else base + i))
    return "".join(chars), tuple(where)


def place_quote(item: DatasetItem, text: str) -> ds.Span | None:
    """The span of a served quote in the item's own turns, found by its text with whitespace
    collapsed on both sides; None when it is found nowhere. The span lands in the turn holding
    its first character, its end clipped to that turn; a start inside a speaker label maps to
    the turn's first character."""
    needle = " ".join(text.split())
    haystack, where = _searchable(item)
    at = haystack.find(needle) if needle else -1
    if at < 0:
        return None
    turn, start = where[at]
    last_turn, last = where[at + len(needle) - 1]
    if turn == 0:
        return ds.Span(0, start, last + 1)
    length = len(item.turns[turn - 1].text)
    end = min(last + 1, length) if last_turn == turn else length
    start = max(start, 0)
    return ds.Span(turn, start, end) if end > start else None


def item_for(source_uri: str, items: Mapping[str, DatasetItem]) -> DatasetItem | None:
    """The dataset item a served address names: the item id itself, the address the run
    uploads it under, or the last segment of an address that ends in it, such as
    `knowledge:<namespace>/<id>`."""
    return items.get(source_uri) or items.get(re.split(r"[/:#]", source_uri)[-1])


def person_of(data: Dataset) -> Callable[[str, ds.Span], str]:
    """The person a gold span names: a whole turn's speaker, else the span's text."""

    def person(item_id: str, span: ds.Span) -> str:
        it = data.items[item_id]
        if span.whole_turn:
            return it.turns[span.turn - 1].speaker
        return (it.turns[span.turn - 1].text if span.turn else it.text)[span.start : span.end]

    return person


def _stated(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or row.get(f"{key}_basis") in UNSTATED_BASES:
        return ""
    return value.strip()


def _stated_due(row: Mapping[str, Any]) -> date | None:
    value = _stated(row, "due")
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


def mined_decisions(
    rows: Sequence[Mapping[str, Any]], data: Dataset
) -> tuple[list[ds.MinedDecision], Counter[str]]:
    """The served review-queue rows as mined decisions, and per origin the quotes found nowhere
    in their item. A quote on no item of the set is dropped."""
    unplaced: Counter[str] = Counter()
    mined = []
    for row in rows:
        quotes = []
        served = ([row["quote"]] if row.get("quote") else []) + list(row.get("more_quotes") or [])
        for q in served:
            item = item_for(
                q.get("source_uri") or (row.get("item") or {}).get("source_uri", ""), data.items
            )
            if item is None:
                continue
            span = place_quote(item, q.get("text") or "")
            if span is None:
                unplaced[item.origin] += 1
            else:
                quotes.append((item.id, span))
        mined.append(
            ds.MinedDecision(
                id=row["memory_id"],
                origin=row.get("origin") or "",
                quotes=tuple(quotes),
                maker=_stated(row, "decision_maker"),
                owner=_stated(row, "owner"),
                due=_stated_due(row),
            )
        )
    return mined, unplaced


def check_served_origins(
    rows: Sequence[Mapping[str, Any]], data: Dataset, origins: Sequence[str]
) -> None:
    """Broken("origin") at the first served decision whose origin the run did not load, or is
    not that of the row's own item, the item it was mined from, whether or not its quotes
    place. Precision counts under the served origin, so a server that names origins
    otherwise would score one origin's decisions under another and leave the first
    unmeasured."""
    for row in rows:
        said = f"decision {row['memory_id']} is served as {row.get('origin') or 'no origin'}"
        item = item_for((row.get("item") or {}).get("source_uri", ""), data.items)
        if row.get("origin") not in origins:
            raise Broken("origin", f"{said}, which the run did not load")
        if item is not None and row["origin"] != item.origin:
            raise Broken("origin", f"{said}, mined from {item.origin} item {item.id}")


# --- results --------------------------------------------------------------------------------


def _figure_json(f: ds.Figure) -> dict[str, Any]:
    return {
        "hits": f.hits,
        "n": f.n,
        "value": None if f.value is None else round(f.value, 4),
        "ci": None if f.ci is None else list(f.ci),
        "state": f.state,
    }


def _origin_entry(data: Dataset, origin: str, state: str, **extra: Any) -> dict[str, Any]:
    gold, verified = data.gold_counts(origin)
    return {
        "state": state,
        "gold": gold,
        "verified": verified,
        "quotes_unplaced": 0,
        "figures": {},
    } | extra


def score(
    data: Dataset,
    origins: Sequence[str],
    mined: Sequence[ds.MinedDecision],
    unplaced: Mapping[str, int],
    model: str,
) -> dict[str, Any]:
    """The results of a finished run: per origin its state and every figure gated. Only
    person-verified gold counts, any other is evidence neither way (`ds.figures`'
    `unchecked`). An origin passes only with enough person-verified gold and every figure
    passing or not measured."""
    items, unchecked = data.scored(origins)
    matching = ds.match(items, data.gold, mined, unchecked=unchecked)
    figs = ds.figures(
        items, data.gold, mined, matching, person=person_of(data), unchecked=unchecked
    )
    report: dict[str, Any] = {}
    for o in STRATUM_ORIGINS:
        if o not in origins:
            report[o] = _origin_entry(data, o, "not_run")
            continue
        gated = ds.gate(figs[o])
        state = "pass" if ds.passes(gated) else "fail"
        if data.gold_counts(o)[1] < VERIFIED_MINIMUM:
            state = "unverified"
        report[o] = _origin_entry(
            data,
            o,
            state,
            quotes_unplaced=unplaced.get(o, 0),
            figures={key: _figure_json(f) for key, f in gated.items()},
        )
    passing = [o for o in STRATUM_ORIGINS if report[o]["state"] == "pass"]
    return {
        "gold_version": data.version,
        "miner_model": model,
        "origins": report,
        "passing": passing,
    }


def broken_results(data: Dataset, origins: Sequence[str], reason: str) -> dict[str, Any]:
    report = {
        o: _origin_entry(data, o, "broken" if o in origins else "not_run") for o in STRATUM_ORIGINS
    }
    return {
        "gold_version": data.version,
        "miner_model": "",
        "state": "broken",
        "reason": reason,
        "origins": report,
        "passing": [],
    }


def read_results(path: Path) -> dict[str, Any]:
    """A results file, a run's or the committed one; InputError("<file>: <problem>")."""
    try:
        results = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise InputError(f"{path}: {e.strerror}") from None
    except json.JSONDecodeError as e:
        raise InputError(f"{path}: not JSON ({e.msg})") from None
    if not isinstance(results, dict):
        raise InputError(f"{path}: needs a results object")
    return results


def _one_line(m: re.Match[str]) -> str:
    return "[" + ", ".join(value.strip() for value in m[1].split(",\n")) + "]"


def dump_json(obj: Any) -> str:
    """JSON as the repository's formatter writes it: objects expanded, arrays of scalars on
    one line."""
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    return re.sub(r"\[\n\s+([^\[\]{}]*?)\n\s*\]", _one_line, text) + "\n"


# --- the page -------------------------------------------------------------------------------


def _number(value: Any) -> str:
    return "–" if value is None else f"{value:.3f}"


def _interval(ci: Any) -> str:
    return "–" if not ci else f"[{ci[0]:.3f}, {ci[1]:.3f}]"


def _threshold(key: str) -> str:
    bound = " (lower bound)" if key == "decision_precision" else ""
    return f"{ds.GATE[key]:.2f}{bound}"


def _words(state: Any) -> str:
    return str(state or "not_run").replace("_", " ")


def _table(
    header: Sequence[str], right: Sequence[bool], rows: Sequence[Sequence[Any]]
) -> list[str]:
    """A Markdown table padded as the repository's formatter pads it; `right` marks the
    right-aligned columns."""
    cells = [list(header)] + [[str(c) for c in row] for row in rows]
    widths = [max(3, *(len(row[i]) for row in cells)) for i in range(len(header))]

    def line(row: Sequence[str]) -> str:
        padded = (
            c.rjust(w) if r else c.ljust(w) for c, w, r in zip(row, widths, right, strict=True)
        )
        return "| " + " | ".join(padded) + " |"

    rule = ["-" * (w - 1) + ":" if r else "-" * w for w, r in zip(widths, right, strict=True)]
    return [line(cells[0]), "| " + " | ".join(rule) + " |", *map(line, cells[1:])]


def _code_or_none(value: Any) -> str:
    return f"`{value}`" if value else "none"


def render_page(result: Mapping[str, Any]) -> str:
    """The results page: each origin's state and counts, then each run origin's figures with
    their 95% Wilson intervals against the gate."""
    origins = result.get("origins", {})
    lines = [
        "# Decision strata results",
        "",
        "<!-- Generated by bench/decision_strata.py from its result file; never edit by hand. -->",
        "",
        "How well decision mining finds, attributes and links decisions on the public decision",
        "stratum, per origin, against gold decisions matched by quote position",
        "([method](./methodology.md#decision-strata), [commands](./running.md#decision-strata)).",
        "The origins that passed are the released default origins in",
        "`server/core/decision_origins.py`.",
        "",
        f"- Gold version: {_code_or_none(result.get('gold_version'))}",
        f"- Miner model: {_code_or_none(result.get('miner_model'))}",
        f"- Released default origins: {', '.join(result.get('passing') or []) or 'none'}",
        "",
    ]
    states = []
    for o in STRATUM_ORIGINS:
        e = origins.get(o, {})
        counts = (e.get("gold", 0), e.get("verified", 0), e.get("quotes_unplaced", 0))
        states.append((o, _words(e.get("state")), *counts))
    header = ("Origin", "State", "Gold decisions", "Person-verified", "Quotes unplaced")
    lines += _table(header, (False, False, True, True, True), states)
    for o in STRATUM_ORIGINS:
        figs = origins.get(o, {}).get("figures") or {}
        if not figs:
            continue
        rows = []
        for key in ds.FIGURE_KEYS:
            f = figs.get(key, {})
            hits = f"{f.get('hits', 0)} / {f.get('n', 0)}"
            measured = (_number(f.get("value")), _interval(f.get("ci")), _threshold(key))
            rows.append((NAMES[key], hits, *measured, _words(f.get("state"))))
        heads = ("Figure", "Hits / n", "Value", "95% interval", "Gate", "State")
        lines += ["", f"## {o}", "", *_table(heads, (False, True, True, False, True, False), rows)]
    return "\n".join(lines) + "\n"


# --- the gate -------------------------------------------------------------------------------


def released_origins(path: Path) -> tuple[str, ...]:
    """The released default origins as the module's one assignment line states them, a
    tuple literal of stratum origins."""
    found = [m[2] for m in _RELEASED_LINE.finditer(path.read_text(encoding="utf-8"))]
    if len(found) != 1:
        raise ReleasedLineError(
            f"{path.name}: the RELEASED_DEFAULT_ORIGINS line is not there exactly once"
        )
    try:
        origins = ast.literal_eval(found[0])
    except (SyntaxError, TypeError, ValueError):
        origins = None
    if not isinstance(origins, tuple) or not all(o in STRATUM_ORIGINS for o in origins):
        raise ReleasedLineError(
            f"{path.name}: RELEASED_DEFAULT_ORIGINS needs a tuple of stratum origins"
        )
    return origins


def rewrite_released(path: Path, origins: Sequence[str]) -> None:
    """Rewrites the one RELEASED_DEFAULT_ORIGINS assignment line; refuses when it is not
    found exactly once."""
    released_origins(path)
    ordered = [o for o in STRATUM_ORIGINS if o in origins]
    literal = "(" + ", ".join(f'"{o}"' for o in ordered) + ("," if len(ordered) == 1 else "") + ")"
    text = _RELEASED_LINE.sub(lambda m: m[1] + literal, path.read_text(encoding="utf-8"))
    path.write_text(text, encoding="utf-8")


def _failing(fig: Mapping[str, Any], key: str) -> str:
    if not fig.get("n"):
        over = "mined decision" if key == "decision_precision" else "gold"
        return f"{NAMES[key]} over no {over}"
    measured, what = fig["value"], ""
    if key == "decision_precision":
        measured, what = fig["ci"][0], " lower bound"
    return f"{NAMES[key]}{what} {measured:.3f} below {ds.GATE[key]:.2f}"


def default_refusal(origin: str, entry: Mapping[str, Any]) -> str:
    """Why a released default origin cannot stay one."""
    state = entry.get("state", "not_run")
    figs = entry.get("figures") or {}
    failing = [
        _failing(figs[k], k) for k in ds.FIGURE_KEYS if figs.get(k, {}).get("state") == "fail"
    ]
    if state == "fail" and failing:
        return f"origin {origin} is a released default origin and fails the gate: {failing[0]}"
    return f"origin {origin} is a released default origin and reads {state}"


def gate_lines(results: Mapping[str, Any]) -> list[str]:
    lines = []
    for o in STRATUM_ORIGINS:
        e = results.get("origins", {}).get(o, {})
        counts = f"gold {e.get('gold', 0)}, person-verified {e.get('verified', 0)}"
        lines.append(f"{o}: {_words(e.get('state'))} ({counts})")
        for key, f in (e.get("figures") or {}).items():
            measured = f"{f['hits']}/{f['n']} {_number(f['value'])} {_interval(f['ci'])}"
            lines.append(f"  {NAMES[key]} {measured} gate {_threshold(key)}: {_words(f['state'])}")
    lines.append(f"passing: {', '.join(results.get('passing') or []) or 'none'}")
    return lines


def gate_command(results_path: Path, *, write: bool, drop: Sequence[str], paths: Paths) -> int:
    results = read_results(results_path)
    print("\n".join(gate_lines(results)))
    if results.get("state") == "broken":
        print(f"the run is broken ({results.get('reason')}): it scores nothing", file=sys.stderr)
        return 1
    origins = results.get("origins", {})
    refusals = [
        default_refusal(o, origins.get(o, {}))
        for o in released_origins(paths.origins)
        if o not in drop and origins.get(o, {}).get("state") != "pass"
    ]
    if refusals:
        print("\n".join(refusals), file=sys.stderr)
        return 1
    if write:
        committed = {**results, "passing": [o for o in results.get("passing", []) if o not in drop]}
        rewrite_released(paths.origins, committed["passing"])
        paths.result.write_text(dump_json(committed), encoding="utf-8")
        paths.page.write_text(render_page(committed), encoding="utf-8")
        print(f"wrote {paths.result.name}, {paths.page.name} and the released default origins")
    return 0


def release_lines(dataset: Path, paths: Paths) -> list[str]:
    """Why the committed result cannot ship: its gold version, its passing origins against the
    released default origins, and a passing origin that does not read pass."""
    committed = read_results(paths.result)
    version, lines = gold_version(dataset), []
    if committed.get("gold_version") != version:
        lines.append(
            f"gold version {committed.get('gold_version') or 'none'} is not the dataset's {version}"
        )
    released, passing = list(released_origins(paths.origins)), list(committed.get("passing") or [])
    if passing != released:
        lines.append(f"passing {passing} is not the released default origins {released}")
    for o in passing:
        state = committed.get("origins", {}).get(o, {}).get("state")
        if state != "pass":
            lines.append(f"origin {o} is passing but reads {state}")
    return lines


# --- the run --------------------------------------------------------------------------------


@dataclass(frozen=True)
class RunContext:
    org: str
    namespace: str
    origins: tuple[str, ...]
    max_spend_usd: float
    started: date
    settle_s: float = SETTLE_S


class Client(Protocol):
    async def call(self, op: str, body: dict[str, Any]) -> Any: ...

    async def upload(self, ctx: RunContext, filename: str, data: bytes) -> dict[str, Any]: ...


class HttpClient:
    """Ops and uploads over HTTP under the admin token."""

    def __init__(self, http: httpx.AsyncClient, base_url: str, token: str) -> None:
        self.http = http
        self.base = base_url.rstrip("/")
        self.token = token

    async def call(self, op: str, body: dict[str, Any]) -> Any:
        """The op's answer. A 5xx is sent again under the call's own idempotency key, so a
        write the server ran before it failed (a `knowledge.ingest` that queued its job)
        replays its answer instead of running twice."""
        url = f"{self.base}/v1/{op}"
        headers = {"Idempotency-Key": secrets.token_hex(16)}
        return await apost_json(
            self.http, url, body, token=self.token, headers=headers, attempts=ATTEMPTS
        )

    async def upload(self, ctx: RunContext, filename: str, data: bytes) -> dict[str, Any]:
        params = {"org": ctx.org, "namespace": ctx.namespace, "filename": filename}
        r = await apost(
            self.http,
            f"{self.base}/v1/knowledge.upload",
            None,
            token=self.token,
            params=params,
            content=data,
            attempts=ATTEMPTS,
        )
        return dict(r.json())


def _cue_time(seconds: float) -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def webvtt(item: DatasetItem) -> bytes:
    """A meeting as a WebVTT transcript: one cue per turn (`_cues`), the speaker as the cue's
    voice, the text escaped so the server reads it back unchanged."""
    lines = ["WEBVTT", ""]
    for n, cue in enumerate(_cues(item), 1):
        lines += [str(n), f"{_cue_time(cue.start)} --> {_cue_time(cue.end)}"]
        lines += [f"<v {cue.speaker}>{html.escape(' '.join(cue.text.split()), quote=False)}", ""]
    return "\n".join(lines).encode()


async def _served(client: Client, op: str, body: dict[str, Any]) -> Any:
    """The op's answer when it served every field the run sent: a server that names one in
    `ignored_args` would run without it, so the run refuses."""
    answer = await client.call(op, body)
    ignored = answer.get("ignored_args") if isinstance(answer, Mapping) else None
    if ignored:
        raise RunRefused(f"{op} does not serve {', '.join(map(str, ignored))}")
    return answer


@dataclass
class UploadLoader:
    """Uploads each item as a file into a collection that mines its uploads, reading the
    namespace's spend after each, so a load past the cap breaks the run before it is done."""

    origin: str
    suffix: str
    format: str  # the format knowledge.formats names for the file
    render: Callable[[DatasetItem], bytes]
    how: str
    jobs: dict[str, str] = field(default_factory=dict)  # ingestion id -> item id

    async def load(self, client: Client, ctx: RunContext, items: Sequence[DatasetItem]) -> None:
        for it in items:
            upload = await client.upload(ctx, f"{it.id}{self.suffix}", self.render(it))
            body = {"org": ctx.org, "namespace": ctx.namespace, "upload_id": upload["upload_id"]}
            body |= {"source_uri": it.id, "title": it.title, "source_modified_at": it.said_at}
            self.jobs[(await client.call("knowledge.ingest", body))["ingestion_id"]] = it.id
            await _check_spend(client, ctx)

    async def ingested(self, client: Client, ctx: RunContext) -> bool:
        """Whether every upload is ingested; a failed one breaks the run."""
        for job, item_id in list(self.jobs.items()):
            body = {"org": ctx.org, "namespace": ctx.namespace, "ingestion_id": job}
            status = await client.call("knowledge.ingest_status", body)
            state = status.get("state", "")
            if state in ("failed", "cancelled"):
                why = f"the ingest of item {item_id} {state}: {status.get('error_code', '')}"
                raise Broken("ingest", why)
            if state not in ("ready", "partial"):
                return False
            del self.jobs[job]
        return True


# The origins a run loads, each a fresh loader per run: no chat, email or issue thread, which
# the server mines under its origin only from a source of that kind reading its upstream.
LOADERS: Mapping[str, Callable[[], UploadLoader]] = {
    "meeting": lambda: UploadLoader(
        "meeting", ".vtt", "transcript", webvtt, "uploads a WebVTT transcript"
    ),
    "document": lambda: UploadLoader(
        "document", ".md", "markdown", lambda it: it.text.encode(), "uploads a Markdown file"
    ),
}


def _queue_body(ctx: RunContext, cursor: str = "", limit: int = 100) -> dict[str, Any]:
    """A review-queue page of every decision, every date, with its quotes. `origin` is left
    unset so a decision served under an origin the run did not load shows too, and breaks
    the run (`check_served_origins`); `_setup` names each run origin once, so a queue that
    refuses one by name refuses the run."""
    body = {"org": ctx.org, "namespace": ctx.namespace, "window_days": 0, "include_quotes": True}
    return body | {"limit": limit, "cursor": cursor}


async def read_queue(client: Client, ctx: RunContext) -> list[dict[str, Any]]:
    """Every decision the review queue lists, every origin and date, with its quotes."""
    rows: list[dict[str, Any]] = []
    cursor = ""
    while True:
        page = await client.call("decision.review_queue", _queue_body(ctx, cursor))
        rows += page.get("rows") or []
        cursor = page.get("next_cursor") or ""
        if not cursor:
            return rows


def _queue_key(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted(
        _canonical([r.get("memory_id"), r.get("version"), r.get("quote"), r.get("more_quotes")])
        for r in rows
    )


async def _cost(client: Client, ctx: RunContext, **extra: Any) -> dict[str, Any]:
    window = {"from_date": ctx.started.isoformat(), "to_date": datetime.now(UTC).date().isoformat()}
    body = {"org": ctx.org, "namespace": ctx.namespace} | window | extra
    return dict(await client.call("cost.summary", body))


async def _check_spend(client: Client, ctx: RunContext) -> None:
    """Broken when the namespace spent more than the run's cap."""
    if (await _cost(client, ctx)).get("total_cost_usd", 0) > ctx.max_spend_usd:
        raise Broken("budget")


async def wait_mined(
    client: Client, ctx: RunContext, run: Sequence[UploadLoader], timeout_s: float
) -> list[dict[str, Any]]:
    """Polls every 30 s until every upload is ingested, then until the review queue lists a
    decision and has read the same for the settle (`SETTLE_S`). An empty queue never
    settles, so a miner that has not started reads broken, never as recall 0. Broken past
    the timeout, or when the namespace spent more than the cap, read at each poll."""
    deadline = _clock() + timeout_s
    last: list[str] | None = None
    since = 0.0
    while _clock() <= deadline:
        ingested = [await loader.ingested(client, ctx) for loader in run]
        await _check_spend(client, ctx)
        if all(ingested):
            rows = await read_queue(client, ctx)
            key = _queue_key(rows)
            if not rows or key != last:
                last, since = key, _clock()
            elif _clock() - since >= ctx.settle_s:
                return rows
        else:
            last = None
        await _sleep(POLL_S)
    raise Broken("timeout")


async def miner_model(client: Client, ctx: RunContext) -> str:
    """The model that mined: the costliest model the namespace's calls booked with no
    embedding tokens."""
    rows = (await _cost(client, ctx, group_by=["model"])).get("rows") or []
    llm = [r for r in rows if r.get("model") and not r.get("embed_tokens")]
    return str(max(llm, key=lambda r: (r.get("cost_usd", 0), r["model"]))["model"]) if llm else ""


async def _setup(client: Client, ctx: RunContext, run: Sequence[UploadLoader]) -> None:
    """The formats the deployment reads, upload mining, then a review-queue read naming each
    run origin. A deployment that reads no file of an origin's format or cannot say whether
    it does, a review queue that refuses a run origin, or a server that ignores a field the
    run sends, refuses the run here, before any item is loaded."""
    scope = {"org": ctx.org, "namespace": ctx.namespace}
    formats = (await _served(client, "knowledge.formats", scope)).get("formats") or []
    available = {f.get("format"): f.get("available") for f in formats}
    for loader in run:
        state = available.get(loader.format, False)
        if state is None:
            raise RunRefused(
                f"knowledge.formats could not read the extractor for {loader.format} files, so"
                f" no {loader.origin} upload is known to ingest: retry once it answers"
            )
        if state is not True:
            raise RunRefused(
                f"the deployment reads no {loader.format} file (knowledge.formats), so every"
                f" {loader.origin} upload would fail: configure an extractor that takes it"
            )
    await _served(client, "collection.settings_set", scope | {"mine_uploads": True})
    for loader in run:
        body = _queue_body(ctx, limit=1) | {"origin": loader.origin}
        await _served(client, "decision.review_queue", body)


async def _stop_mining(client: Client, ctx: RunContext) -> None:
    """Turns upload mining off in the run's namespace however the run ends, so a kept
    namespace spends nothing more on uploads not mined yet; a call that fails is named
    rather than raised, so it cannot hide how the run ended."""
    body = {"org": ctx.org, "namespace": ctx.namespace, "mine_uploads": False}
    try:
        await client.call("collection.settings_set", body)
    except httpx.HTTPError as e:
        print(f"could not turn upload mining off in {ctx.namespace}: {e}", file=sys.stderr)


async def paid_run(
    client: Client, data: Dataset, ctx: RunContext, *, timeout_s: float, keep: bool
) -> dict[str, Any]:
    """Sets mining up in a bench namespace (`_setup`, which refuses a server that does not
    serve what the run sends), loads each origin's items, waits for mining to settle, reads
    the mined decisions and scores them; a failed ingest or request, or a decision served
    under another origin than its item's (`check_served_origins`), breaks the run. Turns
    upload mining off however the setup, the load, the wait and the read end, and erases the
    namespace unless `keep`."""

    async def post(path: str, body: dict[str, Any]) -> Any:
        return await client.call(path.removeprefix("/v1/"), body)

    run = [LOADERS[o]() for o in ctx.origins]
    # Remembered inside the block: the erase on exit covers what the block minted.
    async with erase_on_exit(post, org=ctx.org, keep=keep, scope="namespace"):
        remember_bench_namespace(ctx.org, ctx.namespace)
        await register_bench_namespace(
            post,
            org=ctx.org,
            namespace=ctx.namespace,
            description="decision strata run",
            keep=keep,
        )
        try:
            try:
                await _setup(client, ctx, run)
            except httpx.HTTPError as e:
                raise RunRefused(f"the run's setup failed: {e}") from None
            for loader in run:
                await loader.load(client, ctx, data.of_origin(loader.origin))
            rows = await wait_mined(client, ctx, run, timeout_s)
            model = await miner_model(client, ctx)
            check_served_origins(rows, data, ctx.origins)
            mined, unplaced = mined_decisions(rows, data)
        except (Broken, httpx.HTTPError) as e:
            cut = e if isinstance(e, Broken) else Broken("error", f"a request failed: {e}")
            if cut.detail:
                print(cut.detail, file=sys.stderr)
            return broken_results(data, ctx.origins, cut.reason)
        finally:
            # A refused setup, a cancelled run or an answer of an unexpected shape passes the
            # except above.
            await _stop_mining(client, ctx)
        return score(data, ctx.origins, mined, unplaced, model)


def plan_lines(data: Dataset, origins: Sequence[str], args: argparse.Namespace) -> list[str]:
    cap = f"{args.max_spend_usd:g} USD" if args.max_spend_usd else "--max-spend-usd"
    lines = [
        f"dry run: nothing is called; --paid --max-spend-usd X runs against {args.base_url}",
        f"dataset {args.dataset}: gold version {data.version}",
    ]
    for o in origins:
        gold, verified = data.gold_counts(o)
        counts = f"{len(data.of_origin(o))} items, {gold} gold ({verified} person-verified)"
        lines.append(f"  {o}: {counts}; {LOADERS[o]().how}")
    keep = "kept" if args.keep else "erased"
    return lines + [
        f"mining: upload mining on in the bench namespace, its spend read after each upload"
        f" and every {POLL_S} s against {cap}, and off once the run ends",
        f"wait: every {POLL_S} s until every upload is ingested, then until the review queue"
        f" lists a decision and reads the same for {args.settle_s} s; cap {args.timeout_s} s",
        f"out: {args.out}/results.json and report.md; the bench namespace is {keep}",
    ]


def _origins(value: str) -> tuple[str, ...]:
    asked = [o.strip() for o in value.split(",") if o.strip()]
    unknown = [o for o in asked if o not in STRATUM_ORIGINS]
    if unknown or not asked:
        raise argparse.ArgumentTypeError(f"origins: name some of {', '.join(STRATUM_ORIGINS)}")
    return tuple(o for o in STRATUM_ORIGINS if o in asked)


def _run_origins(value: str) -> tuple[str, ...]:
    origins = _origins(value)
    if unloaded := [o for o in origins if o not in LOADERS]:
        loaded = " and ".join(LOADERS)
        raise argparse.ArgumentTypeError(
            f"origins: a run loads only {loaded} items, none of {', '.join(unloaded)}"
        )
    return origins


def _refusal(args: argparse.Namespace, data: Dataset) -> str:
    """Why a paid run cannot start, before anything is called; '' when it can."""
    if args.max_spend_usd is None or args.max_spend_usd <= 0:
        return "--paid needs --max-spend-usd above 0"
    if not os.environ.get("LOOM_TOKEN"):
        return "--paid needs LOOM_TOKEN, a token that administers the bench namespace"
    if args.settle_s >= args.timeout_s:
        return (
            f"--settle-s {args.settle_s} is not below --timeout-s {args.timeout_s}: the queue"
            " could never read the same for the settle before the run times out"
        )
    if (args.out / "results.json").exists():
        return f"{args.out} holds a run already"
    if check_lines(data):
        return "the gold set fails check: run `check` for its lines"
    return ""


async def _run_paid(
    args: argparse.Namespace, data: Dataset, client: Client | None
) -> dict[str, Any]:
    ctx = RunContext(
        org=args.org,
        namespace=f"bench-decision-strata-{secrets.token_hex(4)}",
        origins=args.origins,
        max_spend_usd=args.max_spend_usd,
        started=datetime.now(UTC).date(),
        settle_s=args.settle_s,
    )
    if client is not None:
        return await paid_run(client, data, ctx, timeout_s=args.timeout_s, keep=args.keep)
    async with httpx.AsyncClient() as http:
        http_client = HttpClient(http, args.base_url, os.environ["LOOM_TOKEN"])
        return await paid_run(http_client, data, ctx, timeout_s=args.timeout_s, keep=args.keep)


def run_command(args: argparse.Namespace, client: Client | None) -> int:
    data = load_dataset(args.dataset)
    if not args.paid:
        print("\n".join(plan_lines(data, args.origins, args)))
        return 0
    refusal = _refusal(args, data)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    try:
        results = asyncio.run(_run_paid(args, data, client))
    except RunRefused as e:
        print(str(e), file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(dump_json(results), encoding="utf-8")
    (args.out / "report.md").write_text(render_page(results), encoding="utf-8")
    print("\n".join(gate_lines(results)))
    if results.get("state") == "broken":
        print(f"broken ({results['reason']}): the run scores nothing", file=sys.stderr)
        return 2
    return 0


# --- the command line -----------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bench/decision_strata.py", description=(__doc__ or "").split("\n\n")[0]
    )
    doc = p.add_mutually_exclusive_group()
    doc.add_argument(
        "--write-doc", action="store_true", help="write the page from the committed result"
    )
    doc.add_argument(
        "--check-doc", action="store_true", help="fail when the page is not the committed result's"
    )
    sub = p.add_subparsers(dest="command")
    check = sub.add_parser("check", help="the gold set's free checks")
    check.add_argument("--dataset", type=Path, default=DATASET)
    check.add_argument(
        "--minimum", type=int, default=0, help="gold decisions each origin needs (0: none)"
    )
    check.add_argument(
        "--scored",
        action="store_true",
        help=f"also count what a run scores on each origin it loads: {VERIFIED_MINIMUM}"
        " person-verified gold decisions, owners and item pairs between those origins' items",
    )
    run = sub.add_parser(
        "run", help="mine and score the stratum on a live server (dry unless --paid)"
    )
    run.add_argument("--base-url", required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--dataset", type=Path, default=DATASET)
    run.add_argument(
        "--origins",
        type=_run_origins,
        default=tuple(LOADERS),
        help="comma-separated, default meeting,document: a run loads no chat, email or issue"
        " thread",
    )
    run.add_argument("--paid", action="store_true", help="run it: mining spends provider money")
    run.add_argument("--max-spend-usd", type=float, default=None)
    run.add_argument("--timeout-s", type=int, default=3600)
    run.add_argument(
        "--settle-s",
        type=int,
        default=SETTLE_S,
        help="seconds the review queue lists a decision and reads the same before the uploads"
        " count as mined",
    )
    run.add_argument("--keep", action="store_true", help="keep the bench namespace")
    run.add_argument("--org", default=os.environ.get("LOOM_ORG", "bench"))
    gate = sub.add_parser("gate", help="each origin's state; --write commits the result")
    gate.add_argument("--results", type=Path, required=True)
    gate.add_argument("--write", action="store_true")
    gate.add_argument(
        "--drop", type=_origins, default=(), help="origins taken off the released default origins"
    )
    release = sub.add_parser("release-check", help="the committed result against the dataset")
    release.add_argument("--dataset", type=Path, default=DATASET)
    return p


def main(
    argv: Sequence[str] | None = None, *, paths: Paths | None = None, client: Client | None = None
) -> int:
    args = parser().parse_args(argv)
    paths = paths or Paths()
    try:
        if args.write_doc or args.check_doc:
            page = render_page(read_results(paths.result))
            if args.write_doc:
                paths.page.write_text(page, encoding="utf-8")
                return 0
            current = paths.page.read_text(encoding="utf-8") if paths.page.exists() else ""
            if current != page:
                print(
                    f"{paths.page.name} is not the committed result's; run --write-doc",
                    file=sys.stderr,
                )
                return 1
            return 0
        if args.command in ("check", "release-check"):
            if args.command == "check":
                lines = check_lines(load_dataset(args.dataset), args.minimum, scored=args.scored)
            else:
                lines = release_lines(args.dataset, paths)
            for line in lines:
                print(line)
            return 1 if lines else 0
        if args.command == "run":
            return run_command(args, client)
        if args.command == "gate":
            return gate_command(args.results, write=args.write, drop=args.drop, paths=paths)
    except (InputError, ReleasedLineError) as e:
        print(str(e), file=sys.stderr)
        return 1 if isinstance(e, InputError) else 2
    parser().print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())

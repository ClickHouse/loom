"""Decisions as first-class records.

A decision is a typed record (schema `decision`, built in and registered on
first use per namespace) PLUS a searchable memory row under the same key
(memory_type="decision") PLUS authored edges to what caused or influenced it.
Nothing here is a new store: precedents are memory.search over the decision
type, the outcome is a record revision that also credits the memories the
deciding run relied on.

Pure helpers (key, field shaping) are kept free of ClickHouse so they are
unit-testable; the handlers own the I/O.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from fastapi import HTTPException

from server.memory.domain.decision_people import FIELD_KEYS
from server.memory.domain.decision_schema import SCHEMA_FIELDS, Stage
from server.memory.domain.decision_statement import alternatives, collapse_ws
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.files import detect_value_files
from server.memory.domain.record_values import coerce_record_value
from server.memory.domain.triples_follow_rows import named_in

MAX_ALTERNATIVES = 10
ALTERNATIVE_CHARS = 300
# What a cut alternative ends in, so a reader and a re-extraction know it was cut.
CUT_MARK = "…"
# What a cut drops before the mark: spaces, ASCII and full-width clause punctuation, the
# ideographic space, and the dashes and slashes a cut may leave.
_CUT_ENDINGS = " .,;:。，、；：\u3000—-/"


def fields_without_key_text(category: str, scenario: str) -> list[str]:
    """The identity fields with no letter or digit to build the key from: punctuation,
    symbols or marks alone."""
    from server.memory.domain.record_identity import canonical_value

    fields = {"category": category, "scenario": scenario}
    return [name for name, value in fields.items() if not canonical_value(name, value)]


def _wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("W", "F")


def _hangul(ch: str) -> bool:
    return unicodedata.name(ch, "").startswith("HANGUL")


def _wide_pair(a: str, b: str) -> bool:
    """Whether a cut may fall between `a` and `b`: two wide characters, unless both are
    Hangul (Korean spaces its words)."""
    return _wide(a) and _wide(b) and not (_hangul(a) and _hangul(b))


def cut_alternative(text: str) -> str:
    """`text` within ALTERNATIVE_CHARS: cut and ending in CUT_MARK when too long, so the
    record, the statement and file detection only see whole tokens (a cut path would name
    another file). The cut falls at the last space before the limit, or later between two
    wide (CJK) characters, which unspaced text has no space for. A first token longer than
    the limit with neither, such as a path or unspaced Thai, leaves CUT_MARK alone."""
    if len(text) <= ALTERNATIVE_CHARS:
        return text
    room = ALTERNATIVE_CHARS - len(CUT_MARK)
    space = text.rfind(" ", 0, room + 1)
    # Down to the space, or to 1: never a pair of the last character and the first.
    lowest = max(space, 0)
    wide = next((i for i in range(room, lowest, -1) if _wide_pair(text[i - 1], text[i])), -1)
    end = max(space, wide)
    # The mark follows a word, not the punctuation or dash a cut left before it.
    kept = text[:end].rstrip(_CUT_ENDINGS) if end > 0 else ""
    return kept + CUT_MARK


def is_cut(alternative: str) -> bool:
    """Whether the record cut `alternative`: it ends in CUT_MARK, or it is ALTERNATIVE_CHARS
    long, as a stored one cut there with no mark is."""
    return alternative.endswith(CUT_MARK) or len(alternative) >= ALTERNATIVE_CHARS


def clean_alternatives(items: list[str], *, cut: bool = True) -> list[str]:
    """The alternatives a record keeps: whitespace collapsed, deduplicated in any case, at
    most MAX_ALTERNATIVES, each cut by `cut_alternative` unless `cut` is False. Two that
    read alike once cut are one either way, so an uncut list counts as the record will."""
    out: list[str] = []
    seen: set[str] = set()
    for a in items or []:
        t = collapse_ws(a)
        if not t:
            continue
        cut_t = cut_alternative(t)
        if cut_t.lower() not in seen:
            seen.add(cut_t.lower())
            out.append(cut_t if cut else t)
        if len(out) >= MAX_ALTERNATIVES:
            break
    return out


def _as_stored(name: str, value: Any) -> Any:
    """A payload's value as the record stores it: the alternatives, a list, as one text
    with a line for each."""
    return "\n".join(value) if name == "alternatives" and isinstance(value, list) else value


def record_fields(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Shape a decision payload into memory.record.write field inputs.
    Absent optional fields are written as state='absent' so a later revision
    can distinguish "not recorded" from an empty string."""
    fields: dict[str, dict[str, Any]] = {}
    for spec in SCHEMA_FIELDS:
        name = spec["name"]
        val = _as_stored(name, payload.get(name))
        if val is None or (isinstance(val, str) and not val.strip()):
            fields[name] = {"state": "absent"}
        else:
            fields[name] = {"value": val, "state": "value"}
    return fields


def _judged(spec: Mapping[str, Any], value: Any) -> None:
    """Raise the refusal a record write answers for `value` in the decision field `spec`,
    as the code declares the field."""
    coerce_record_value(
        value,
        str(spec["type"]),
        field_name=str(spec["name"]),
        enum_values=list(spec.get("enum_values") or []),
    )


# The record keys beside a person's name, which a version that leaves the name out holds
# no value of.
_BESIDE_NAME: Final = {name: FIELD_KEYS[name][1:] for name in ("decision_maker", "owner")}


def restated(payload: Mapping[str, Any], *, sent: Collection[str]) -> dict[str, Any]:
    """`payload`, the record of a version written over a stored record, as the version
    restates it. `sent` names the fields the version's caller set, every field for a
    first version; a value under any other name is the stored record's, as stored or in
    the form its composer builds from it (a text stripped, a person read back, the
    alternatives cleaned), and one its field refuses is left out (None, which the record
    stores `absent`). A record write refuses such a value for what its caller sends; one
    read back from a stored record is the record's, and a version restates only what its
    fields take. A value under a name of `sent` stays, for the write to judge, also when
    it equals the stored one. The two are told by the name alone, never by comparing the
    values, so each composer names in `sent` every field its caller can set. The
    alternatives are judged as the text the record stores. A person's name left out takes
    the reference and basis beside it: the reference names the person too, and a read
    takes the person from it first."""
    out = dict(payload)
    for spec in SCHEMA_FIELDS:
        name = spec["name"]
        value = _as_stored(name, out.get(name))
        if name in sent or not isinstance(value, (str, int, float)) or value == "":
            continue
        try:
            _judged(spec, value)
        except HTTPException:
            out[name] = None
            out.update({key: None for key in _BESIDE_NAME.get(name, ()) if key in out})
    return out


def check_values(payload: Mapping[str, Any]) -> None:
    """Raise the refusal a record write answers for a value of the record `payload` its
    field refuses, by the decision's fields as the code declares them. A decision write
    runs it before it writes the row, so a refused value stores neither row nor record."""
    fields = record_fields(dict(payload))
    for spec in SCHEMA_FIELDS:
        field = fields[spec["name"]]
        if field["state"] == "value":
            _judged(spec, field["value"])


_TEXT_FIELDS = ("category", "scenario", "outcome", "reasoning")


def label_fields(payload: dict[str, Any]) -> list[str]:
    """The stored fields the row's sensitivity and attribute labels read."""
    names = (*_TEXT_FIELDS, "realized_outcome")
    texts = [str(payload.get(f) or "") for f in names] + alternatives(payload)
    return [t for t in texts if t.strip()]


def blacklist_fields(payload: dict[str, Any]) -> list[str]:
    """Every caller-written field of the decision as the record stores it: what the
    blacklist reads, the label fields plus `decision_maker`, `owner` and `run_id`."""
    extra = [str(payload.get(f) or "") for f in ("decision_maker", "owner", "run_id")]
    return label_fields(payload) + [t for t in extra if t.strip()]


def decision_files(payload: dict[str, Any]) -> list[str] | None:
    """The files the decision's text names, as the record stores it (never the realized
    outcome's); None when it names none, so a re-record keeps the row's files."""
    texts = [str(payload.get(f) or "") for f in _TEXT_FIELDS] + alternatives(payload)
    return detect_value_files("\n".join(texts)) or None


def kept_names(stored: Sequence[str], before: Sequence[str], after: Sequence[str]) -> list[str]:
    """The names on a decision's row (`stored`) that a rewrite of its texts from `before` to
    `after` keeps: each one except those `before` writes and `after` no longer does, by the
    name test a revision keeps a row's entities by (`named_in`). A name neither side
    writes stays: one a quote the rewrite leaves alone writes, or one the entity extractor
    read into the text."""
    names = public_entities(stored)
    gone = set(named_in("\n".join(before), names)) - set(named_in("\n".join(after), names))
    return [n for n in names if n not in gone]


def has_outcome(record: dict[str, Any]) -> bool:
    """decision.outcome recorded what happened: the decision was acted on, and a re-record
    or a delete would lose the outcome."""
    return bool(str(record.get("realized_outcome") or "").strip())


def stage_of(tagged_proposed: bool, record: dict[str, Any]) -> Stage:
    """The stage a decision reads at: proposed when its row is tagged so and no outcome is
    recorded (an outcome means it was acted on)."""
    return "proposed" if tagged_proposed and not has_outcome(record) else "decided"


def parse_record_json(raw: Any) -> dict[str, Any]:
    try:
        v = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}

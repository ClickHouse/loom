"""Parsing the extractor's JSON reply into facts, and recognising and
salvaging a reply the output budget cut off.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from server.llm.json_text import strip_code_fence
from server.memory.app.extract.keys import _sanitize_key
from server.memory.app.extract.models import (
    MAX_DERIVED_PER_FACT,
    ExtractedFact,
    ExtractionError,
)
from server.memory.app.extract.scope_parse import parse_scope
from server.memory.domain import memory_stage
from server.memory.domain import temporal_confidence as _temporal_confidence
from server.memory.domain.graph_quality import canonical_entity_text, stored_triple
from server.memory.domain.search_text import canonicalize_verb

# not a setting: the digits of a linked index sent as text: nine name any place in a reply
_INDEX_DIGITS = 9

# Chunk banners ("Part 2 of 61", "part 2 of the document"). "part 2 of Dune" and chapters stay.
_MESSAGE_FRAMING = re.compile(
    r"^(?:the\s+)?user\s+is\s+(?:reading|viewing|sharing|sending)\s+"
    r"(?:part|page|chunk|section)\s+\d+\s+of\s+(?:\d+\b|the\s+(?:document|file)\b)",
    re.IGNORECASE,
)


def reply_payload(text: str) -> dict[str, Any]:
    """The JSON object of a model reply: the first `{` to the last `}`, the most
    permissive reading. Raises `ExtractionError` when there is none, or none `json.loads`
    reads: besides a JSON error it refuses an integer of more digits than `int` converts
    (a plain `ValueError`) and nesting past the interpreter's limit (`RecursionError`)."""
    candidate = strip_code_fence(text)
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ExtractionError(f"no JSON object in LLM response: {text[:200]!r}")
    try:
        payload: dict[str, Any] = json.loads(candidate[start : end + 1])
    except (ValueError, RecursionError) as e:
        raise ExtractionError(f"invalid JSON in LLM response: {e}") from e
    return payload


def relation_triple(
    rel: dict[str, Any],
) -> tuple[tuple[str, str, str], tuple[str, str, str]] | None:
    """One `{"s", "v", "o"}` relation of a reply as `(stored, written)`, or None where the
    triple writer drops it, as a point write refuses it. `stored` is the triple as the
    writer stores it (`stored_triple`), which two spellings of one triple share, so it
    dedupes; `written` is what the writer is given: the subject and object lower-cased,
    the verb as written with whitespace normalised, since the writer stems it once, as it
    does a point write's, and a stem stemmed again can change (found -> find)."""
    s = str(rel.get("s", "")).strip().lower()
    v = " ".join(str(rel.get("v", "")).split())
    o = str(rel.get("o", "")).strip().lower()
    stored = stored_triple(s, v, o)
    return (stored, (s, v, o)) if stored else None


def _numeric_value(raw: Any) -> float | None:
    """A derived operand's `numeric_value`; None, as for one that has none, when the
    model wrote something that is not a finite number (`1e999`, `NaN`, an integer past a
    float): a sum over it would be no number."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _parse_fact_list(
    text: str,
    *,
    discards: list[str] | None = None,
) -> list[ExtractedFact]:
    """The LLM may wrap JSON in markdown fences or add a preamble — strip
    those defensively before parsing.

    `discards`, when given, receives one short reason per fact object the
    parser dropped (non-dict, missing key or value, or a chunk banner).
    The caller counts them as `dropped_parse` instead of losing them silently.
    """
    payload = reply_payload(text)
    raw_facts = payload.get("facts", [])
    if not isinstance(raw_facts, list):
        raise ExtractionError(
            f"expected 'facts' to be a list, got {type(raw_facts).__name__}",
        )
    facts: list[ExtractedFact] = []
    for raw in raw_facts:
        if not isinstance(raw, dict):
            if discards is not None:
                discards.append(f"not_an_object:{type(raw).__name__}")
            continue
        key = str(raw.get("key", "")).strip()
        value = str(raw.get("value", "")).strip()
        if not key or not value:
            if discards is not None:
                discards.append(f"missing_{'key' if not key else 'value'}:{key or '?'}")
            continue
        if _MESSAGE_FRAMING.match(value):
            if discards is not None:
                discards.append(f"message_framing:{key}")
            continue
        raw_tags = raw.get("tags", [])
        if isinstance(raw_tags, list):
            tags = [str(t).strip().lower() for t in raw_tags if isinstance(t, (str, int))][:4]
        else:
            tags = []
        raw_entities = raw.get("entities", [])
        if isinstance(raw_entities, list):
            entities = [
                str(e).strip().lower()
                for e in raw_entities
                if isinstance(e, (str, int)) and str(e).strip()
            ][:6]
            # Dedup preserving order — LLMs sometimes repeat names.
            entities = list(dict.fromkeys(entities))
        else:
            entities = []
        topics = _parse_topics(raw.get("topics", []), entities)
        entity_types = _parse_entity_types(raw.get("entity_types"), entities)
        raw_linked = raw.get("linked_keys", [])
        # The prompt instructs the LLM to link by integer index; the caller
        # resolves "__idx:N" against existing_memories post-parse. A digit may
        # arrive JSON-serialized as a string ("3"), so accept that too: ASCII digits,
        # at most the nine that name any place in the list (`str.isdigit` passes
        # digits `int` refuses and sets no length).
        linked_keys: list[str] = []
        if isinstance(raw_linked, list):
            for lk in raw_linked[:3]:
                if isinstance(lk, bool):
                    continue
                digits = lk.strip() if isinstance(lk, str) else ""
                if isinstance(lk, int):
                    linked_keys.append(f"__idx:{lk}")
                elif digits.isascii() and digits.isdigit() and len(digits) <= _INDEX_DIGITS:
                    linked_keys.append(f"__idx:{int(digits)}")
        raw_sources = raw.get("source_message_indices", [])
        source_message_indices: list[int] = []
        if isinstance(raw_sources, list):
            seen_source_indices: set[int] = set()
            for idx_raw in raw_sources[:3]:
                try:
                    idx = int(idx_raw)
                except (TypeError, ValueError, OverflowError):
                    continue
                if idx < 0 or idx in seen_source_indices:
                    continue
                seen_source_indices.add(idx)
                source_message_indices.append(idx)
        # ISO shape only (YYYY-MM-DD[THH:MM:SS]); anything else → None.
        # Date-only is padded to a full datetime for CH compat.
        raw_anchor = raw.get("temporal_anchor")
        temporal_anchor: str | None = None
        if isinstance(raw_anchor, str) and raw_anchor.strip():
            anchor_str = raw_anchor.strip()[:19]
            if re.match(r"^\d{4}-\d{2}-\d{2}", anchor_str):
                if len(anchor_str) == 10:
                    anchor_str = anchor_str + "T00:00:00"
                temporal_anchor = anchor_str
        temporal_confidence = _temporal_confidence.coerce(
            raw.get("temporal_confidence"), has_anchor=temporal_anchor is not None
        )
        raw_valid = raw.get("valid_at")
        valid_at: str | None = None
        if isinstance(raw_valid, str) and raw_valid.strip():
            valid_str = raw_valid.strip()[:19]
            if re.match(r"^\d{4}-\d{2}-\d{2}", valid_str):
                if len(valid_str) == 10:
                    valid_str = valid_str + "T00:00:00"
                valid_at = valid_str
        raw_valid_to = raw.get("valid_to")
        valid_to: str | None = None
        if isinstance(raw_valid_to, str) and raw_valid_to.strip():
            vt_str = raw_valid_to.strip()[:19]
            if re.match(r"^\d{4}-\d{2}-\d{2}", vt_str):
                if len(vt_str) == 10:
                    vt_str = vt_str + "T00:00:00"
                valid_to = vt_str

        # Bounded to a short phrase so it can't smuggle the whole
        # transcript into the embed text. Empty / non-string → "".
        raw_topic = raw.get("question_topic")
        raw_evidence = raw.get("evidence")
        evidence = str(raw_evidence).strip()[:400] if isinstance(raw_evidence, str) else ""
        question_topic = ""
        if isinstance(raw_topic, str) and raw_topic.strip():
            question_topic = " ".join(raw_topic.split())[:120]

        raw_relations = raw.get("relations", [])
        # Each triple as written under the triple the writer stores, so two spellings of
        # one triple are one relation (`acme's` and `acme`, `founded by` and `founded_by`).
        relations: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        if isinstance(raw_relations, list):
            for rel in raw_relations[:4]:
                if isinstance(rel, dict) and (pair := relation_triple(rel)):
                    stored, written = pair
                    relations.setdefault(stored, written)

        # Per-occurrence operands for cross-session count/sum/date-diff. The predicate
        # as written: the derived writer stems it once, as it does a bulk write's, and
        # occurrences group on that stem.
        raw_derived = raw.get("derived", [])
        derived: list[dict[str, object]] = []
        if isinstance(raw_derived, list):
            for d in raw_derived[:MAX_DERIVED_PER_FACT]:
                if not isinstance(d, dict):
                    continue
                obj = str(d.get("object", "")).strip()
                pred = " ".join(str(d.get("predicate", "")).split())
                # Dropped as the writer drops it: a predicate that stems to under two.
                if not obj or len(canonicalize_verb(pred)) < 2:
                    continue
                occ = str(d.get("occurred_at", "")).strip() or (temporal_anchor or "")
                derived.append(
                    {
                        "predicate": pred,
                        "object": obj[:200],
                        "category": str(d.get("category", "")).strip().lower()[:80],
                        "numeric_value": _numeric_value(d.get("numeric_value")),
                        "unit": str(d.get("unit", "")).strip().lower()[:24],
                        "occurred_at": occ,
                    }
                )
        # Foresight window, carried only when it is an object.
        _raw_fs = raw.get("foresight")
        _foresight: dict[str, Any] | None = dict(_raw_fs) if isinstance(_raw_fs, dict) else None
        stage, value = _parse_stage(raw.get("stage"), value)
        facts.append(
            ExtractedFact(
                memory_key=_sanitize_key(key),
                value=value,
                tags=tags,
                entities=entities,
                entity_types=entity_types,
                linked_keys=linked_keys,
                source_message_indices=source_message_indices,
                relations=list(relations.values()),
                derived=derived,
                temporal_anchor=temporal_anchor,
                temporal_confidence=temporal_confidence,
                valid_at=valid_at,
                valid_to=valid_to,
                foresight=_foresight,
                about=_parse_about(raw.get("about")),
                forget=raw.get("forget") is True,
                question_topic=question_topic,
                topics=topics,
                evidence=evidence,
                stage=stage,
                scope=parse_scope(raw.get("scope")),
            )
        )
    return facts


# A stage whose first word is "proposed", in any case, then what the model wrote after it:
# "proposed — floated by the assistant; no user reply". `sep` is the punctuation between
# the two. "proposal" and "proposedly" are other words.
_PROPOSED_STAGE = re.compile(
    r"\s*proposed\b(?P<sep>[\s:,;(—–-]*)(?P<tail>.*)", re.IGNORECASE | re.DOTALL
)


def _parse_stage(raw_stage: object, value: str) -> tuple[str, str]:
    """(stage, value) of a fact whose stage starts with the word "proposed". The coding
    prompt asks for that word alone and for the hedge on the value, but the model sometimes
    writes the hedge after the word ("proposed — floated by the assistant; no user reply").
    That hedge moves onto a value that has none; any other words after "proposed" are
    dropped. The value's hedge is then written in the one form the prompt asks for
    (`memory_stage.canonical_hedge`), so `decided_value` cuts it once the idea is decided.
    ("", value) for any other fact: its value as written."""
    match = _PROPOSED_STAGE.match(raw_stage) if isinstance(raw_stage, str) else None
    if match is None:
        return "", value
    tail = match["tail"].strip()
    if "(" in match["sep"]:  # "proposed (floated by the user)"
        tail = tail.removesuffix(")").rstrip()
    if memory_stage.is_hedge(tail) and not memory_stage.has_hedge(value):
        # The option, then the hedge, as the prompt's example writes it: no full stop between.
        value = f"{value.removesuffix('.')} — {tail}"
    return "proposed", memory_stage.canonical_hedge(value)


def _parse_about(raw_about: object) -> str:
    """Whose fact it is: "other", "agent" (a rule the assistant states about
    itself) or "user" for anything else."""
    about = str(raw_about or "").strip().lower()
    return about if about in ("other", "agent") else "user"


_MAX_TYPE_CHARS = 200  # not a setting: the longest name `namespace.register_ontology` takes


def _parse_entity_types(raw_types: object, entities: list[str]) -> dict[str, str]:
    """The extractor's `entity_types`: each key that names one of the fact's
    `entities` (compared canonical), to its type lowercased. The write keeps only the
    namespace's accepted types."""
    if not isinstance(raw_types, dict):
        return {}
    named = {canonical_entity_text(e) for e in entities}
    out: dict[str, str] = {}
    for raw_entity, raw_type in raw_types.items():
        entity = canonical_entity_text(str(raw_entity))
        if entity in named and isinstance(raw_type, str) and raw_type.strip():
            out[entity] = raw_type.strip().lower()[:_MAX_TYPE_CHARS]
    return out


_MAX_TOPICS = 3
_MAX_TOPIC_CHARS = 80


def _parse_topics(raw_topics: object, entities: list[str]) -> list[str]:
    """Concept phrases from the extractor: lowercase, trimmed, deduped, at
    most _MAX_TOPICS, never a bare copy of an entity (that is what the
    entities field is for) and never a single stopword-length token."""
    if not isinstance(raw_topics, list):
        return []
    ents = {e.lower() for e in entities}
    out: list[str] = []
    seen: set[str] = set()
    for t in raw_topics:
        if not isinstance(t, (str, int)):
            continue
        text = " ".join(str(t).strip().lower().split())[:_MAX_TOPIC_CHARS].strip(" .,;:")
        if len(text) < 3 or text in ents or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= _MAX_TOPICS:
            break
    return out


def _looks_truncated(text: str) -> bool:
    """Heuristic truncation detector for a JSON-object response: the text
    opens a JSON object but its braces/brackets never re-balance. A parse
    failure of this shape means max_tokens cut the output mid-stream — a
    same-budget retry would truncate at the same place."""
    candidate = (text or "").strip().strip("`")
    start = candidate.find("{")
    if start == -1:
        return False
    body = candidate[start:]
    return body.count("{") > body.count("}") or body.count("[") > body.count("]")


def _salvage_fact_objects(text: str) -> list[dict[str, object]] | None:
    """Recover the complete fact objects from a truncated extraction
    response. Walks the `"facts"` array decoding one object at a time and
    stops at the first incomplete one — a partial trailing object is
    dropped, never completed by guesswork. Returns None when no complete
    object exists (caller falls through to the hard failure)."""
    candidate = strip_code_fence(text)
    key = candidate.find('"facts"')
    if key == -1:
        return None
    arr = candidate.find("[", key)
    if arr == -1:
        return None
    decoder = json.JSONDecoder()
    objs: list[dict[str, object]] = []
    i = arr + 1
    n = len(candidate)
    while i < n:
        while i < n and candidate[i] in " \t\r\n,":
            i += 1
        if i >= n or candidate[i] != "{":
            break
        try:
            obj, end = decoder.raw_decode(candidate, i)
        except (ValueError, RecursionError):  # as `reply_payload` reads a reply
            break
        if isinstance(obj, dict):
            objs.append(obj)
        i = end
    return objs or None

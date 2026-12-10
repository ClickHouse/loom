"""Local entity and relation extraction on labeled service notes.

Compares extractors on one labeled corpus of synthetic service ownership and
dependency notes, with a fixed set of entity types (service, datastore, team,
person) and relation types (owned_by, depends_on). No hosted provider; only
the Loom arms need a Loom server. Each arm runs in its own process, so its peak
memory and cold start are its own.

Arms (`--arms`, comma-separated):

  writer  the labels themselves, as a writer passing `entities` and `relations`
          on `memory.set` supplies them: the reference, at no compute.
  rules   regular expressions written with the corpus templates. It checks the
          pipeline end to end; its scores say nothing about unseen notes.
  spans   one span model that extracts entities and relations in one pass,
          zero-shot on the declared types (`--span-model`). Needs
          `pip install "gliner2[local]==2.2.0"` and the model files, from the hub or
          from a local directory.
  chat    a local chat model behind an OpenAI-compatible endpoint
          (`--chat-base-url`, `--chat-model`), asked for the declared types as
          JSON. No credential is sent unless `--chat-token-env` names the
          variable that holds one. Its compute is the model server's, so memory is not reported.
  loom-extract
          each note through `memory.set_from_messages` on a Loom server
          (`--loom-url`), so the server's own extractor (`LOOM_LLM_PROVIDER`,
          `LOOM_LLM_MODEL`) writes the triples, read back with `facts.list`.
          Both Loom arms count under `loom_rejected` the declared triples the
          parse drops and those of them that are a labeled relation reversed;
          precision is over the triples it accepts.
  loom-stated
          the spans arm's candidates written through `memory.set` as `entities`
          and `relations`, read back with `facts.list`; `round_trip_lost` lists
          each written relation that did not come back.

The Loom arms write one namespace per arm and note under `--loom-run`, in the
org `--loom-org`, with the token in `LOOM_API_KEY`. Each namespace is registered
as a bench namespace before its first write and erased when the arm ends, fails
or is interrupted, which needs an org-admin token; `--keep-namespaces` keeps
them. The graph keeps no entity types and stores names normalised, so an
endpoint read back takes the span and type of the entity it names among those the
writer stated: the span model's for loom-stated, the labels for loom-extract,
whose entity scores are therefore an upper bound. A Loom arm's entities are the
endpoints of the relations read back. A triple
carries the server's `llm_model` as its `adapter_name` whichever extractor stated
it, so the triples a client-side extractor passed on `memory.set` cannot be
expired on their own with `facts.expire_by_adapter`. A Loom arm's result and the
`--check-retire` report name the server under `instrument`: its version, build
commit, LLM and embedder, from `/v1/health`.

Reported per arm: entity precision and recall (exact span and type), span
accuracy (exact boundaries among predictions that overlap a labeled entity of
their type), relation precision and recall (endpoints matched by overlap),
wrong-direction relations, corrections per note (the edits that turn the
candidates into the labels: a proxy for the time spent correcting them),
notes per second, CPU seconds per note, cold start and peak memory, false
relations by category, and, per negation wording, how many denied relations
the arm extracted, matched by direction, relation and endpoint spans whatever
their types: each one is a wrong edge in the graph. Coverage
is the share of notes the arm answered; a note it skipped scores as no
candidates, and an arm whose model cannot be loaded is reported unavailable.

A spans, chat or loom-stated arm binds a relation's endpoints to the entities
its model's answer lists. A relation of a declared type that names a span of the
note the answer lists as no entity is dropped, because an endpoint with no
stated type cannot be checked against the relation's signature, and counted
under `untyped_endpoint_relations`.

The corpus (`bench/fixtures/service_notes.jsonl`) holds plain statements,
inverted word order, several relations in one note, negated dependencies,
ambiguous names, and notes that state only relations outside the declared
set. A note that denies a relation labels it under `denied`, with its
wording under `negation`. `--write-fixture` regenerates it from the templates
below.

`--check-retire` writes each note with two or more relations through
`memory.set` on `--loom-url`, revises it to a value without its first relation
(`memory.update_by_id`), deletes it (`memory.delete`) and erases its namespace
(`erasure.request`). It reads `facts.list` and `facts.traverse` from the dropped
relation's head after each step, and again `--settle-s` after the revision; the
read after the delete waits as long. It reports one verdict per note and step,
each walk node's hop, and `revise_walk_hop`, the hop at which the settled walk
after the revision still reaches the dropped relation's tail. A write the server
refuses with a 5xx is sent up to three times. The check registers each namespace
as a bench namespace and erases every one it registered when it ends, fails or
is interrupted, as a Loom arm does.

`--rescore FILE` recomputes, with no model and no server, what the raw output a
run file stores decides: the quality fields of a chat arm from its replies and of
loom-extract from its triples, read against the labels of `--dataset`, and the
verdicts of a `--check-retire` file from its reads. Every measured field is kept.
An arm the file holds no such output of is copied unchanged and named;
loom-stated is one, as its triples were read against the span model's typed
entities, which the file does not hold. `--out` writes the result.

Cost: no hosted provider is called, so a run costs machine time only. The
default arms and `--rescore` need no model and no server and take seconds. A
span arm downloads its model (0.9 GB base, 2 GB large) and a chat arm needs a
local model server (about 2 GB for a 3B model). On 8 CPUs the 240 notes take
about 2 minutes (base), 5 (large), 33 (chat) and 14 (loom-stated), loom-extract
about an hour for 60 notes, and `--check-retire` about 17 minutes for its 30
notes, most of them in the two settled reads and the erasure of each namespace.

    PYTHONPATH=$PWD .venv/bin/python bench/local_relation_extraction.py \
        --arms writer,rules,spans,chat --chat-base-url http://localhost:11434/v1 \
        --chat-model <model> --out bench/out/local_relation_extraction.json
    PYTHONPATH=$PWD .venv/bin/python bench/local_relation_extraction.py \
        --rescore bench/results/local_relation_extraction_chat.json
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import random
import re
import resource
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "service_notes.jsonl"

ENTITY_TYPES = ("service", "datastore", "team", "person")
# relation -> (head types, tail types)
RELATION_SIGNATURE: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "owned_by": (("service", "datastore"), ("team", "person")),
    "depends_on": (("service",), ("service", "datastore")),
}
RELATION_TYPES = tuple(RELATION_SIGNATURE)
CATEGORIES = ("plain", "inverted", "multi", "negated", "ambiguous", "undeclared")


@dataclass(frozen=True)
class Entity:
    start: int
    end: int
    type: str

    def overlaps(self, other: Entity) -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class Relation:
    head: Entity
    type: str
    tail: Entity


@dataclass(frozen=True)
class Note:
    id: str
    category: str
    text: str
    entities: tuple[Entity, ...]
    relations: tuple[Relation, ...]
    # The relation the note states does not hold, and the wording that says so.
    denied: tuple[Relation, ...] = ()
    negation: str = ""


@dataclass
class Extraction:
    entities: list[Entity] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    # Relations of a declared type a parser dropped because an endpoint is a span of the
    # note that the model's answer lists as no entity. An endpoint with no stated type
    # cannot be checked against the relation's signature, so it is counted, not typed.
    untyped_endpoint_relations: int = 0


class ExtractorUnavailable(RuntimeError):
    """The arm's model cannot be loaded or reached; no note is extracted."""


class NoteSkipped(RuntimeError):
    """The arm gave no usable answer for one note."""


def signature_allows(rel: Relation) -> bool:
    heads, tails = RELATION_SIGNATURE[rel.type]
    return rel.head.type in heads and rel.tail.type in tails and rel.head != rel.tail


# --------------------------------------------------------------------------- corpus

_SERVICES = (
    "checkout-api auth-gateway billing-worker search-indexer inventory-api pricing-engine "
    "report-builder notification-service cart-service fraud-scorer image-resizer "
    "export-scheduler rate-limiter profile-api shipping-planner invoice-renderer"
).split()
_DATASTORES = (
    "ledger-db orders-postgres events-kafka session-redis metrics-clickhouse catalog-db "
    "audit-postgres queue-redis"
).split()
_TEAMS = [
    f"{n} team" for n in ("payments", "platform", "growth", "data infra", "storefront", "risk")
]
_PERSONS = (
    "Mara Lindqvist",
    "Tomas Okafor",
    "Ines Carvalho",
    "Devi Ranganathan",
    "Jonas Petrov",
    "Aiko Morland",
)
# One-word service names that are also ordinary words or team names.
_AMBIGUOUS = "search billing atlas beacon identity compass".split()
# Words that name no entity: where a service is deployed, what it is written in.
_DEPLOY_TARGETS = "eu-west us-east ap-south staging production".split()
_LANGUAGES = "Go Rust Kotlin Java Python".split()

# (category, template, relations as (head slot, type, tail slot)). A slot's first
# letter is its type: s service, d datastore, t team, p person; w (where it is
# deployed) and l (language) name no entity.
# `{ts}` is "<the note's first service> team".
_TEMPLATES: tuple[tuple[str, str, tuple[tuple[str, str, str], ...]], ...] = (
    ("plain", "{s} is owned by the {t}.", (("s", "owned_by", "t"),)),
    ("plain", "{d} is owned by the {t}.", (("d", "owned_by", "t"),)),
    ("plain", "{s} belongs to the {t}.", (("s", "owned_by", "t"),)),
    ("plain", "Owner of {s}: {p}.", (("s", "owned_by", "p"),)),
    ("plain", "{s} depends on {s2}.", (("s", "depends_on", "s2"),)),
    ("plain", "{s} reads from {d} on every request.", (("s", "depends_on", "d"),)),
    ("plain", "{s} calls {s2} to authorise each request.", (("s", "depends_on", "s2"),)),
    ("plain", "{s} needs {d} to start.", (("s", "depends_on", "d"),)),
    ("inverted", "The {t} owns {s}.", (("s", "owned_by", "t"),)),
    ("inverted", "{p} is the owner of {s}.", (("s", "owned_by", "p"),)),
    ("inverted", "{s2} is a dependency of {s}.", (("s", "depends_on", "s2"),)),
    ("inverted", "{d} backs {s}.", (("s", "depends_on", "d"),)),
    ("inverted", "{s2} is called by {s} during checkout.", (("s", "depends_on", "s2"),)),
    (
        "multi",
        "{s} is owned by the {t} and depends on {d}.",
        (("s", "owned_by", "t"), ("s", "depends_on", "d")),
    ),
    (
        "multi",
        "The {t} owns {s}, which calls {s2} and reads from {d}.",
        (("s", "owned_by", "t"), ("s", "depends_on", "s2"), ("s", "depends_on", "d")),
    ),
    (
        "multi",
        "{s} depends on {s2} and {d}; {p} is the owner.",
        (("s", "depends_on", "s2"), ("s", "depends_on", "d"), ("s", "owned_by", "p")),
    ),
    ("negated", "{s} no longer depends on {s2}.", ()),
    ("negated", "{s} does not depend on {d}; the migration removed that call.", ()),
    ("negated", "The {t} is not the owner of {s}.", ()),
    ("negated", "{s} stopped reading from {d} after the cutover.", ()),
    (
        "negated",
        "{s} was moved away from the {t}; {p} is the owner now.",
        (("s", "owned_by", "p"),),
    ),
    ("ambiguous", "The {ts} owns {s}.", (("s", "owned_by", "ts"),)),
    ("ambiguous", "{s} depends on {s2}.", (("s", "depends_on", "s2"),)),
    ("ambiguous", "{s} is owned by the {t}, not the {ts}.", (("s", "owned_by", "t"),)),
    ("ambiguous", "{s} reads from {d}.", (("s", "depends_on", "d"),)),
    ("undeclared", "{s} is deployed to {w}.", ()),
    ("undeclared", "{s} is written in {l}.", ()),
    ("undeclared", "The {t} reviewed the {s} runbook.", ()),
    ("undeclared", "{p} asked about {d} retention.", ()),
    ("undeclared", "{s} and {s2} share a dashboard.", ()),
    ("undeclared", "The deploy window moves to Tuesday.", ()),
)
# Templates that deny a relation: template -> (wording, denied relation). Extracting
# the denied relation would put a wrong edge in the graph.
_DENIED: dict[str, tuple[str, tuple[str, str, str]]] = {
    "{s} no longer depends on {s2}.": ("no longer depends", ("s", "depends_on", "s2")),
    "{s} does not depend on {d}; the migration removed that call.": (
        "does not depend",
        ("s", "depends_on", "d"),
    ),
    "The {t} is not the owner of {s}.": ("is not the owner", ("s", "owned_by", "t")),
    "{s} stopped reading from {d} after the cutover.": (
        "stopped reading",
        ("s", "depends_on", "d"),
    ),
    "{s} was moved away from the {t}; {p} is the owner now.": (
        "moved away",
        ("s", "owned_by", "t"),
    ),
    "{s} is owned by the {t}, not the {ts}.": ("owned by X, not Y", ("s", "owned_by", "ts")),
}
NEGATION_FORMS = tuple(form for form, _ in _DENIED.values())


_SLOT_TYPE = {"s": "service", "d": "datastore", "t": "team", "p": "person"}
_SLOT_RE = re.compile(r"\{(\w+)\}")
_PER_CATEGORY = {
    "plain": 80,
    "inverted": 40,
    "multi": 30,
    "negated": 40,
    "ambiguous": 25,
    "undeclared": 25,
}


def _slot_values(category: str, slots: list[str], rng: random.Random) -> dict[str, str]:
    """A value for each slot, distinct within the note."""
    services = _AMBIGUOUS if category == "ambiguous" else _SERVICES
    pools = {
        "s": services,
        "d": _DATASTORES,
        "t": _TEAMS,
        "p": _PERSONS,
        "w": _DEPLOY_TARGETS,
        "l": _LANGUAGES,
    }
    values: dict[str, str] = {}
    for slot in slots:
        if slot == "ts":
            continue
        free = [v for v in pools[slot[0]] if v not in values.values()]
        values[slot] = rng.choice(free)
    if "ts" in slots:
        values["ts"] = f"{values['s']} team"
    return values


def render(category: str, template: str, relations: Any, rng: random.Random) -> Note:
    """One note from a template, with the character span of every entity slot."""
    slots = _SLOT_RE.findall(template)
    values = _slot_values(category, slots, rng)
    text, spans, at = "", {}, 0
    for m in _SLOT_RE.finditer(template):
        text += template[at : m.start()]
        slot, value = m.group(1), values[m.group(1)]
        if slot[0] in _SLOT_TYPE:
            spans[slot] = Entity(len(text), len(text) + len(value), _SLOT_TYPE[slot[0]])
        text += value
        at = m.end()
    text += template[at:]
    text = text[0].upper() + text[1:]
    rels = tuple(Relation(spans[h], t, spans[o]) for h, t, o in relations)
    entities = tuple(sorted(spans.values(), key=lambda e: e.start))
    if template not in _DENIED:
        return Note("", category, text, entities, rels)
    form, (h, t, o) = _DENIED[template]
    return Note("", category, text, entities, rels, (Relation(spans[h], t, spans[o]),), form)


def generate(seed: int = 7) -> list[Note]:
    """The corpus: each category's templates in turn, no text twice."""
    rng = random.Random(seed)
    notes: list[Note] = []
    seen: set[str] = set()
    for category, count in _PER_CATEGORY.items():
        templates = [t for t in _TEMPLATES if t[0] == category]
        made = attempts = 0
        while made < count and attempts < count * 50:
            _, template, relations = templates[attempts % len(templates)]
            attempts += 1
            note = render(category, template, relations, rng)
            if note.text in seen:
                continue
            seen.add(note.text)
            made += 1
            notes.append(replace(note, id=f"{category}-{made:03d}"))
    return notes


def note_to_json(note: Note) -> dict[str, Any]:
    index = {e: i for i, e in enumerate(note.entities)}
    out: dict[str, Any] = {
        "id": note.id,
        "category": note.category,
        "text": note.text,
        "entities": [
            {"start": e.start, "end": e.end, "type": e.type, "text": note.text[e.start : e.end]}
            for e in note.entities
        ],
        "relations": [
            {"head": index[r.head], "type": r.type, "tail": index[r.tail]} for r in note.relations
        ],
    }
    if note.denied:
        out["denied"] = [
            {"head": index[r.head], "type": r.type, "tail": index[r.tail]} for r in note.denied
        ]
        out["negation"] = note.negation
    return out


def note_from_json(raw: dict[str, Any]) -> Note:
    entities = tuple(Entity(e["start"], e["end"], e["type"]) for e in raw["entities"])

    def relations(key: str) -> tuple[Relation, ...]:
        return tuple(
            Relation(entities[r["head"]], r["type"], entities[r["tail"]]) for r in raw.get(key, ())
        )

    return Note(
        raw["id"],
        raw["category"],
        raw["text"],
        entities,
        relations("relations"),
        relations("denied"),
        raw.get("negation", ""),
    )


def load_notes(path: Path) -> list[Note]:
    return [note_from_json(json.loads(line)) for line in path.read_text().splitlines() if line]


def write_fixture(path: Path) -> int:
    notes = generate()
    path.write_text("".join(json.dumps(note_to_json(n)) + "\n" for n in notes))
    return len(notes)


# --------------------------------------------------------------------------- scoring


@dataclass
class Counts:
    notes: int = 0
    answered: int = 0
    entity_tp: int = 0
    entity_fp: int = 0
    entity_fn: int = 0
    span_exact: int = 0
    span_overlap: int = 0
    relation_tp: int = 0
    relation_fp: int = 0
    relation_fn: int = 0
    wrong_direction: int = 0
    corrections: int = 0

    def add(self, other: Counts) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


def _same_edge(pred: Relation, gold: Relation) -> bool:
    """Same relation type and direction, each endpoint overlapping its labeled span."""
    return (
        pred.type == gold.type and pred.head.overlaps(gold.head) and pred.tail.overlaps(gold.tail)
    )


def _matches(pred: Relation, gold: Relation) -> bool:
    """The same edge with each endpoint of its labeled type."""
    return (
        _same_edge(pred, gold)
        and pred.head.type == gold.head.type
        and pred.tail.type == gold.tail.type
    )


def score_note(note: Note, got: Extraction | None) -> Counts:
    """One note's counts; `got` None is a skipped note, scored as no candidates."""
    c = Counts(notes=1, answered=int(got is not None))
    got = got or Extraction()
    gold_entities, pred_entities = set(note.entities), set(got.entities)
    c.entity_tp = len(gold_entities & pred_entities)
    c.entity_fp = len(pred_entities - gold_entities)
    c.entity_fn = len(gold_entities - pred_entities)
    # A prediction that overlaps a labeled entity of its type found it; exact or not.
    missed = set(gold_entities - pred_entities)
    boundary_fixes = 0
    for p in sorted(pred_entities - gold_entities, key=lambda e: e.start):
        near = next((g for g in missed if g.type == p.type and g.overlaps(p)), None)
        if near is not None:
            missed.discard(near)
            boundary_fixes += 1
    c.span_exact = c.entity_tp
    c.span_overlap = c.entity_tp + boundary_fixes

    open_gold = list(dict.fromkeys(note.relations))
    unmatched: list[Relation] = []
    for rel in dict.fromkeys(got.relations):
        hit = next((g for g in open_gold if _matches(rel, g)), None)
        if hit is None:
            unmatched.append(rel)
        else:
            open_gold.remove(hit)
            c.relation_tp += 1
    c.relation_fp, c.relation_fn = len(unmatched), len(open_gold)
    for rel in unmatched:
        flipped = Relation(rel.tail, rel.type, rel.head)
        if any(_matches(flipped, g) for g in note.relations):
            c.wrong_direction += 1
    # One edit moves a boundary or flips a direction; the rest are adds and deletes.
    flips = min(c.wrong_direction, c.relation_fn)
    c.corrections = (
        c.entity_fp + c.entity_fn - boundary_fixes + c.relation_fp + c.relation_fn - flips
    )
    return c


def denied_extracted(note: Note, got: Extraction) -> int:
    """Candidates that state a relation the note says does not hold. The graph edge is
    wrong whatever types the endpoints were given, so types are left to precision."""
    return sum(any(_same_edge(rel, d) for d in note.denied) for rel in dict.fromkeys(got.relations))


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def summarize(c: Counts) -> dict[str, Any]:
    return {
        "notes": c.notes,
        "coverage": _ratio(c.answered, c.notes),
        "entity_precision": _ratio(c.entity_tp, c.entity_tp + c.entity_fp),
        "entity_recall": _ratio(c.entity_tp, c.entity_tp + c.entity_fn),
        "span_accuracy": _ratio(c.span_exact, c.span_overlap),
        "relation_precision": _ratio(c.relation_tp, c.relation_tp + c.relation_fp),
        "relation_recall": _ratio(c.relation_tp, c.relation_tp + c.relation_fn),
        "relation_false_positives": c.relation_fp,
        "wrong_direction": c.wrong_direction,
        "corrections_per_note": _ratio(c.corrections, c.notes),
    }


def quality_fields(notes: list[Note], answers: list[Extraction | None]) -> dict[str, Any]:
    """What the labels say of one arm's answers, the same for a run and for a rescore of
    what it stored: the scores over all notes and by category, and the denied relations
    stated, by wording. A note with no answer (None) scores as no candidates."""
    total, by_category = Counts(), {c: Counts() for c in CATEGORIES}
    denied = dict.fromkeys(NEGATION_FORMS, 0)
    for note, got in zip(notes, answers, strict=True):
        counts = score_note(note, got)
        total.add(counts)
        by_category[note.category].add(counts)
        if note.denied and got is not None:
            denied[note.negation] += denied_extracted(note, got)
    out = summarize(total)
    out["by_category"] = {c: summarize(v) for c, v in by_category.items() if v.notes}
    out["denied_relations_extracted"] = denied
    return out


# --------------------------------------------------------------------------- arms


class WriterArm:
    """The labels, as a writer who passes entities and relations supplies them."""

    in_process = True

    def __init__(self, notes: list[Note]) -> None:
        self._by_text = {n.text: n for n in notes}
        self.version = "labels"

    def load(self) -> None:
        return None

    def extract(self, text: str) -> Extraction:
        note = self._by_text[text]
        return Extraction(list(note.entities), list(note.relations))


_TEAM_RE = re.compile(r"\b[Tt]he ((?:[a-z]+ ){1,2}team)\b")
_PERSON_RE = re.compile(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b")
_HYPHENATED_RE = re.compile(r"\b[A-Za-z][a-z0-9]*(?:-[a-z0-9]+)+\b")
_DATASTORE_SUFFIXES = ("db", "postgres", "kafka", "redis", "clickhouse")
_NEGATION_RE = re.compile(r"\b(no longer|not|stopped|away from)\b")
# What stands between two entities -> (relation, whether the first one is the head).
_BETWEEN: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (re.compile(r"\b(is owned by|belongs to)\b"), "owned_by", True),
    (re.compile(r"\b(owns|is the owner of)\b"), "owned_by", False),
    (re.compile(r"^: $"), "owned_by", True),
    (re.compile(r"\b(depends on|reads from|calls|needs)\b"), "depends_on", True),
    (re.compile(r"\b(is a dependency of|is called by|backs)\b"), "depends_on", False),
)


class RulesArm:
    """Patterns written with the templates: a check of the pipeline, not a model."""

    in_process = True
    version = "rules"

    def load(self) -> None:
        return None

    def _entities(self, text: str) -> list[Entity]:
        found = [Entity(m.start(1), m.end(1), "team") for m in _TEAM_RE.finditer(text)]
        found += [Entity(m.start(), m.end(), "person") for m in _PERSON_RE.finditer(text)]
        for m in _HYPHENATED_RE.finditer(text):
            kind = "datastore" if m.group().rsplit("-", 1)[1] in _DATASTORE_SUFFIXES else "service"
            found.append(Entity(m.start(), m.end(), kind))
        return sorted(found, key=lambda e: e.start)

    def extract(self, text: str) -> Extraction:
        entities = self._entities(text)
        relations: list[Relation] = []
        for first, second in zip(entities, entities[1:], strict=False):
            between = text[first.end : second.start]
            if _NEGATION_RE.search(between):
                continue
            for pattern, rel_type, first_is_head in _BETWEEN:
                if pattern.search(between):
                    head, tail = (first, second) if first_is_head else (second, first)
                    relation = Relation(head, rel_type, tail)
                    if signature_allows(relation):
                        relations.append(relation)
                    break
        return Extraction(entities, relations)


# The relation descriptions the span model reads; it answers under "<type>: <description>".
_SPAN_RELATIONS = {
    "owned_by": "a service or datastore is owned by a team or person",
    "depends_on": "a service depends on another service or datastore",
}


class SpansArm:
    """One span model that extracts entities and relations in one pass, zero-shot."""

    in_process = True

    def __init__(self, span_model: str, threshold: float) -> None:
        self._id, self._threshold = span_model, threshold
        self.version = span_model
        self._model: Any = None
        self._schema: Any = None
        self.extra: dict[str, Any] = {"untyped_endpoint_relations": 0}

    def load(self) -> None:
        try:
            from importlib.metadata import version

            from gliner2 import GLiNER2

            self._model = GLiNER2.from_pretrained(self._id)
            self._schema = (
                self._model.create_schema().entities(list(ENTITY_TYPES)).relations(_SPAN_RELATIONS)
            )
        except Exception as e:  # noqa: BLE001 — a missing package or model is a reported outcome
            raise ExtractorUnavailable(f"{type(e).__name__}: {e}") from e
        self.version += f" (gliner2 {version('gliner2')})"

    def extract(self, text: str) -> Extraction:
        found = self._model.extract(
            text, self._schema, threshold=self._threshold, include_spans=True
        )
        got = parse_span_output(text, found)
        self.extra["untyped_endpoint_relations"] += got.untyped_endpoint_relations
        return got


def parse_span_output(text: str, found: dict[str, Any]) -> Extraction:
    """The span model's answer as spans of `text`. A relation endpoint keeps the model's
    own span and takes its type from an entity with the same text; a relation with an
    endpoint that has none is dropped and counted."""
    entities = sorted(
        {
            Entity(int(e["start"]), int(e["end"]), kind)
            for kind, hits in (found.get("entities") or {}).items()
            if kind in ENTITY_TYPES
            for e in hits
        },
        key=lambda e: (e.start, e.type),
    )
    type_of = {text[e.start : e.end].lower(): e.type for e in entities}
    relations: list[Relation] = []
    untyped = 0
    for key, pairs in (found.get("relation_extraction") or {}).items():
        rel_type = key.split(":", 1)[0].strip()
        if rel_type not in RELATION_SIGNATURE:
            continue
        for pair in pairs:
            head_type = type_of.get(str(pair["head"]["text"]).lower())
            tail_type = type_of.get(str(pair["tail"]["text"]).lower())
            if head_type is None or tail_type is None:
                untyped += 1  # the model's endpoints are spans of the note
                continue
            head = Entity(int(pair["head"]["start"]), int(pair["head"]["end"]), head_type)
            tail = Entity(int(pair["tail"]["start"]), int(pair["tail"]["end"]), tail_type)
            relation = Relation(head, rel_type, tail)
            if signature_allows(relation) and relation not in relations:
                relations.append(relation)
    return Extraction(entities, relations, untyped)


_CHAT_PROMPT = """\
Extract entities and relations from the note. Use only these types.

Entity types: service, datastore, team, person.
Relation types:
  owned_by: head is a service or datastore, tail is the team or person that owns it now.
  depends_on: head is a service, tail is the service or datastore it depends on now.

Copy each entity's text exactly as it appears in the note. Leave out a relation the note
negates or states as ended, and any relation of another type. Return only JSON:
{"entities": [{"text": "...", "type": "..."}],
 "relations": [{"head": "...", "type": "...", "tail": "..."}]}
"""


class ChatArm:
    """A local chat model behind an OpenAI-compatible endpoint."""

    in_process = False

    def __init__(self, base_url: str, model: str, timeout_s: float, token_env: str = "") -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model, self._timeout_s = model, timeout_s
        # No credential unless the caller names one for this endpoint: an inherited
        # provider key must not reach an arbitrary model server.
        self._token_env = token_env
        self.version = model
        self._client: Any = None
        # Each reply, so a parser change can rescore the arm without the model.
        self.extra: dict[str, Any] = {"chat_replies": [], "untyped_endpoint_relations": 0}

    def _ask(self, text: str) -> str:
        body = {
            "model": self._model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": _CHAT_PROMPT},
                {"role": "user", "content": text},
            ],
        }
        from _http import post_json

        token = os.environ.get(self._token_env, "") if self._token_env else ""
        reply = post_json(self._client, self._url, body, token=token, timeout_s=self._timeout_s)
        return str(reply["choices"][0]["message"]["content"])

    def load(self) -> None:
        if not self._model:
            raise ExtractorUnavailable("no --chat-model")
        try:
            import httpx

            if self._client is None:
                self._client = httpx.Client(timeout=self._timeout_s)
            self._ask("checkout-api depends on ledger-db.")
        except Exception as e:  # noqa: BLE001 — an unreachable model server is a reported outcome
            raise ExtractorUnavailable(f"{type(e).__name__}: {e}") from e

    def extract(self, text: str) -> Extraction:
        try:
            reply = self._ask(text)
            self.extra["chat_replies"].append(reply)
            got = parse_chat_reply(text, reply)
        except Exception as e:  # noqa: BLE001 — one bad reply skips its note, not the run
            raise NoteSkipped(f"{type(e).__name__}: {e}") from e
        self.extra["untyped_endpoint_relations"] += got.untyped_endpoint_relations
        return got


def parse_chat_reply(text: str, reply: str) -> Extraction:
    """The reply's last non-empty JSON object as spans of `text`; an entity not found in the
    note is dropped. Some models print an empty object before the answer. A relation binds
    its endpoints to listed entities; one that names a span of the note the reply lists as
    no entity is dropped and counted."""
    decoder, objects, brace = json.JSONDecoder(), [], reply.index("{")
    while brace >= 0:
        try:
            obj, end = decoder.raw_decode(reply, brace)
            objects.append(obj)
        except json.JSONDecodeError:
            end = brace + 1  # a brace in the prose around the answer
        brace = reply.find("{", end)
    data: dict[str, Any] = next((o for o in reversed(objects) if o), {})
    by_surface: dict[str, Entity] = {}
    taken: list[Entity] = []
    lowered = text.lower()
    # Longest first: a short name listed before a longer one holding it must not take its span.
    listed = [r for r in data.get("entities") or [] if isinstance(r, dict)]
    for raw in sorted(listed, key=lambda r: -len(str(r.get("text", "")))):
        surface, kind = str(raw.get("text", "")), str(raw.get("type", ""))
        if not surface or kind not in ENTITY_TYPES or surface.lower() in by_surface:
            continue
        at = lowered.find(surface.lower())
        while at >= 0:
            entity = Entity(at, at + len(surface), kind)
            if not any(entity.overlaps(t) for t in taken):
                by_surface[surface.lower()] = entity
                taken.append(entity)
                break
            at = lowered.find(surface.lower(), at + 1)
    relations: list[Relation] = []
    untyped = 0
    for raw in data.get("relations") or []:
        names = [str(raw.get(side, "")).lower() for side in ("head", "tail")]
        head, tail = by_surface.get(names[0]), by_surface.get(names[1])
        if head is None or tail is None or raw.get("type") not in RELATION_SIGNATURE:
            unbound = [n for n in names if n not in by_surface]
            # Counted when the relation is declared and each unbound endpoint is a span
            # of the note. The tuple is searched by equality, so a `type` that is not a
            # string is no declared relation and cannot raise here.
            if unbound and raw.get("type") in RELATION_TYPES:
                untyped += all(n and n in lowered for n in unbound)
            continue
        relation = Relation(head, str(raw["type"]), tail)
        if signature_allows(relation) and relation not in relations:
            relations.append(relation)
    return Extraction(sorted(taken, key=lambda e: e.start), relations, untyped)


# Loom stores a relation lemmatised ("owned_by" -> "own_by"); the verbs that state a
# declared relation, and whether subject and object come reversed ("the team owns X").
_LOOM_RELATIONS = {
    "own_by": ("owned_by", False),
    "maintain_by": ("owned_by", False),
    "own": ("owned_by", True),
    "maintain": ("owned_by", True),
    "owner_of": ("owned_by", True),
    "depend_on": ("depends_on", False),
    "read_from": ("depends_on", False),
    "call": ("depends_on", False),
    "use": ("depends_on", False),
    "back": ("depends_on", True),
}


def _named(text: str, stated: tuple[Entity, ...] | list[Entity], name: str) -> list[Entity]:
    """The stated entities a graph endpoint may name, those it spells exactly first. The
    graph keeps no entity types and stores names normalised ("audit-postgres" as
    "audit-postgre"), so an endpoint is read as a stated entity its name falls in."""
    # Hyphens, spaces and underscores read alike on both sides, whatever each spells;
    # one character for one keeps the note's offsets.
    lowered = re.sub(r"[ _-]", "-", text.lower())
    form = re.sub(r"[ _-]", "-", name.lower())
    if not form:
        return []
    spelled = [e for e in stated if lowered[e.start : e.end] == form]
    near: list[Entity] = []
    at = lowered.find(form)
    while at >= 0:
        found = Entity(at, at + len(form), "")
        near += [e for e in stated if e.overlaps(found) and e not in spelled + near]
        at = lowered.find(form, at + 1)
    return spelled + near


def parse_loom_facts(
    text: str, stated: tuple[Entity, ...] | list[Entity], rows: list[dict[str, Any]]
) -> Extraction:
    """`facts.list` rows as spans of `text`, read as the first pair of stated entities
    whose types fit the relation; a row of another relation, or one whose endpoints name
    no such pair, is dropped."""
    relations: list[Relation] = []
    for row in rows:
        declared = _LOOM_RELATIONS.get(str(row["relation"]))
        if declared is None:
            continue
        rel_type, reversed_ = declared
        subjects = _named(text, stated, str(row["subject"]))
        objects = _named(text, stated, str(row["object"]))
        heads, tails = (objects, subjects) if reversed_ else (subjects, objects)
        relation = next(
            (
                Relation(h, rel_type, t)
                for h in heads
                for t in tails
                if not h.overlaps(t) and signature_allows(Relation(h, rel_type, t))
            ),
            None,
        )
        if relation is not None and relation not in relations:
            relations.append(relation)
    entities = sorted({e for r in relations for e in (r.head, r.tail)}, key=lambda e: e.start)
    return Extraction(entities, relations)


def rejected_rows(
    note: Note, stated: tuple[Entity, ...] | list[Entity], rows: list[dict[str, Any]]
) -> dict[str, int]:
    """The declared-relation rows the parse drops, which precision does not see; read
    subject for object, a dropped row that states a labeled relation is `reversed`."""
    counts = {"declared": 0, "rejected": 0, "reversed": 0}
    for row in rows:
        if str(row["relation"]) not in _LOOM_RELATIONS:
            continue
        counts["declared"] += 1
        if parse_loom_facts(note.text, stated, [row]).relations:
            continue
        counts["rejected"] += 1
        flipped = {**row, "subject": row["object"], "object": row["subject"]}
        back = parse_loom_facts(note.text, stated, [flipped]).relations
        counts["reversed"] += any(_matches(r, g) for r in back for g in note.relations)
    return counts


def stated_facts(text: str, relations: list[Relation]) -> list[list[str]]:
    """Relations as `memory.set` takes them: (subject, relation, object) in the note's words."""
    return [
        [text[r.head.start : r.head.end], r.type, text[r.tail.start : r.tail.end]]
        for r in relations
    ]


def lost_in_graph(text: str, written: list[Relation], back: list[Relation]) -> list[Relation]:
    """Written relations with no relation read back between the same names; the graph
    keys an entity by its name and keeps no type, so neither span nor type is compared."""

    def key(r: Relation) -> tuple[str, str, str]:
        head, tail = text[r.head.start : r.head.end], text[r.tail.start : r.tail.end]
        return (head.lower(), r.type, tail.lower())

    found = {key(r) for r in back}
    return [r for r in written if key(r) not in found]


def server_instrument(health: dict[str, Any]) -> dict[str, Any]:
    """The server a Loom result was read from: its version and the embedder, LLM and build
    that `run_metadata` names. Named fields only: the health answer also holds the
    server's host name and process id, which a run file must not carry."""
    try:
        from bench.quality import run_metadata
    except ImportError:  # run from bench/ without the repository root on the path
        from quality import run_metadata
    return {"server_version": str(health.get("version") or ""), **run_metadata(health)}


def _bench_namespaces() -> Any:
    """`bench/bench_namespaces.py`, which holds the names this process registered."""
    try:
        from bench import bench_namespaces
    except ImportError:  # run from bench/ without the repository root on the path
        import bench_namespaces
    return bench_namespaces


class LoomExtractArm:
    """Each note through `memory.set_from_messages` in a namespace of its own (the
    extractor reads a namespace's memories, so notes sharing one leak into each other),
    read back with `facts.list`. Each namespace is registered as a bench namespace before
    its first write; `erasing` erases them when the arm ends."""

    in_process = False
    name = "loom-extract"

    def __init__(
        self, notes: list[Note], base_url: str, run: str, org: str = "default", keep: bool = False
    ) -> None:
        self._by_text = {n.text: n for n in notes}
        self._url, self._run = base_url.rstrip("/"), run
        self._org, self._keep = org, keep
        self._token = os.environ.get("LOOM_API_KEY", "")
        self._client: Any = None
        self.version = "loom"
        self.extra: dict[str, Any] = {
            "instrument": {},  # the server, read at load
            "loom_triples": {},
            "loom_rejected": {"declared": 0, "rejected": 0, "reversed": 0},
        }

    def _post(self, op: str, body: dict[str, Any], attempts: int = 1) -> Any:
        from _http import post_json

        body = {"org": self._org, "agent": "bench", **body}
        return post_json(
            self._client,
            f"{self._url}/v1/{op}",
            body,
            token=self._token,
            timeout_s=900,
            attempts=attempts,
        )

    def _bookkeeping(self, path: str, body: dict[str, Any]) -> Any:
        """The POST the namespace helpers send a registration or an erasure through."""
        return self._post(path.removeprefix("/v1/"), body)

    def register(self, namespace: str) -> None:
        """A bench namespace, registered before its first write and remembered for the
        erasure. Capture stays the server's default: the arm asks no question. A refused
        registration is logged by the helper and the write goes on."""
        names = _bench_namespaces()
        names.remember_bench_namespace(self._org, namespace)
        names.register_bench_namespace_sync(
            self._bookkeeping,
            org=self._org,
            namespace=namespace,
            description="local relation extraction: one service note",
            capture=False,
            keep=self._keep,
        )

    def erasing(self) -> contextlib.AbstractContextManager[None]:
        """A block that erases, when it exits, the namespaces registered inside it: after
        the last note, after an error and after an interrupt. `--keep-namespaces` keeps
        them, registered so that the idle collector leaves them."""
        return _bench_namespaces().erase_on_exit_sync(
            self._bookkeeping, org=self._org, keep=self._keep
        )

    def load(self) -> None:
        try:
            import httpx

            self._client = httpx.Client()
            health = self._client.get(f"{self._url}/v1/health", timeout=10).json()
        except Exception as e:  # noqa: BLE001 — an unreachable server is a reported outcome
            raise ExtractorUnavailable(f"{type(e).__name__}: {e}") from e
        self.version = f"loom {health.get('version', '?')}"
        self.extra["instrument"] = server_instrument(health)

    def _write(self, note: Note, namespace: str) -> tuple[Entity, ...] | list[Entity]:
        """Write the note; the typed entities the graph's names are read back against."""
        wrote = self._post(
            "memory.set_from_messages",
            {
                "namespace": namespace,
                "messages": [{"role": "user", "content": note.text}],
                "llm_cache": False,
            },
        )
        self.version = f"loom {wrote['llm_provider']}:{wrote['llm_model']}"
        # The extractor states no types: its endpoints take the labels', an upper bound.
        return note.entities

    def extract(self, text: str) -> Extraction:
        note = self._by_text[text]
        # Per arm too: arms run in one invocation must not read each other's triples.
        namespace = f"{self._run}-{self.name}-{note.id}"
        self.register(namespace)
        try:
            stated = self._write(note, namespace)
            listed = self._post(
                "facts.list",
                {
                    "namespace": namespace,
                    "include_sources": True,
                    "provenance": ["extracted", "inferred"],
                    "limit": 100,
                },
            )
        except Exception as e:  # noqa: BLE001 — one failed write or read skips its note
            raise NoteSkipped(f"{type(e).__name__}: {e}") from e
        rows = listed["rows"]
        self.extra["loom_triples"][note.id] = [
            [r["subject"], r["relation"], r["object"]] for r in rows
        ]
        for k, n in rejected_rows(note, stated, rows).items():
            self.extra["loom_rejected"][k] += n
        return parse_loom_facts(text, stated, rows)


class LoomStatedArm(LoomExtractArm):
    """The span model's candidates written through `memory.set` as `entities` and
    `relations`, read back from the graph. Reports each relation that did not come back."""

    name = "loom-stated"

    def __init__(
        self,
        notes: list[Note],
        base_url: str,
        run: str,
        spans: SpansArm,
        org: str = "default",
        keep: bool = False,
    ) -> None:
        super().__init__(notes, base_url, run, org, keep)
        self._spans = spans
        self.extra["round_trip_lost"] = []
        self.extra["untyped_endpoint_relations"] = 0

    def load(self) -> None:
        super().load()
        self._spans.load()
        self.version += f", {self._spans.version}"

    def _write(self, note: Note, namespace: str) -> tuple[Entity, ...] | list[Entity]:
        got = self._spans.extract(note.text)
        self.extra["untyped_endpoint_relations"] += got.untyped_endpoint_relations
        self._written = got.relations[:8]  # memory.set takes at most 8
        self._post(
            "memory.set",
            {
                "namespace": namespace,
                "memory_key": f"note-{note.id}",
                "value": note.text,
                "entities": sorted({note.text[e.start : e.end] for e in got.entities}),
                "relations": stated_facts(note.text, self._written),
            },
        )
        return got.entities

    def extract(self, text: str) -> Extraction:
        back = super().extract(text)
        note = self._by_text[text]
        lost = lost_in_graph(text, self._written, back.relations)
        if lost:
            self.extra["round_trip_lost"].append(
                {"note": note.id, "relations": stated_facts(text, lost)}
            )
        return back


# A revision's close is a mutation the next read may not see yet: the graph is read at
# once and again after `--settle-s`. `revise_walk` and `delete_walk` judge the settled
# traversal apart: it walks co-occurrence edges, not the relations `facts.list` reads.
RETIRE_STEPS = ("set", "revise_at_once", "revise", "revise_walk", "delete", "delete_walk", "erase")
# Requests a write of the retirement check sends before a 5xx ends the check.
RETIRE_WRITE_ATTEMPTS = 3

# The entities of one `facts.traverse` walk: each with the hop that reached it, or the
# names alone as a run file written without hops holds them.
Walk = dict[str, int] | list[str]
GraphRead = tuple[list[dict[str, Any]], Walk]


def judge_retire(
    text: str, written: list[Relation], dropped: list[Relation], reads: dict[str, GraphRead]
) -> dict[str, bool]:
    """Whether the graph holds what the source states after each step. `reads` maps a step
    to the `facts.list` rows and the `facts.traverse` entities read after it: after the write
    every relation is there; after the revision the kept ones are and the dropped ones are
    not, and the settled traversal from the seed no longer reaches a dropped relation's
    tail (`revise_walk`); after the delete `facts.list` returns no row (`delete`) and the
    traversal no entity (`delete_walk`); after the erasure neither returns anything."""
    stated = [e for r in written for e in (r.head, r.tail)]
    kept = [r for r in written if r not in dropped]

    def holds(step: str) -> bool:
        rows, nodes = reads[step]
        back = parse_loom_facts(text, stated, rows).relations
        if step == "set":
            return not lost_in_graph(text, written, back)
        if step.startswith("revise"):
            gone = lost_in_graph(text, dropped, back)
            return not lost_in_graph(text, kept, back) and len(gone) == len(dropped)
        if step == "delete":
            return not rows
        return not rows and not nodes

    verdict = {step: holds(step) for step in reads}
    if "revise" in reads:
        walked = {e for node in reads["revise"][1] for e in _named(text, stated, node)[:1]}
        verdict["revise_walk"] = not any(r.tail in walked for r in dropped)
    if "delete" in reads:
        verdict["delete_walk"] = not reads["delete"][1]
    return verdict


def dropped_endpoint_hop(
    text: str, written: list[Relation], dropped: list[Relation], nodes: Walk
) -> int | None:
    """The hop at which a walk reaches a dropped relation's tail: None when it does not, or
    when the walk is names alone."""
    if not isinstance(nodes, dict):
        return None
    stated = [e for r in written for e in (r.head, r.tail)]
    tails = {r.tail for r in dropped}
    hops = [hop for node, hop in nodes.items() if tails & set(_named(text, stated, node)[:1])]
    return min(hops, default=None)


def retire_entry(note: Note, erasure: Any, reads: dict[str, GraphRead]) -> dict[str, Any]:
    """One note of the retirement report: the erasure's status, a verdict per step, the hop
    at which the settled walk after the revision reaches the dropped relation's tail, and
    the reads they are judged from. The check drops a note's first relation."""
    written = list(note.relations)
    dropped = written[:1]
    verdict = judge_retire(note.text, written, dropped, reads)
    settled = reads["revise"][1] if "revise" in reads else []
    return {
        "note": note.id,
        "erasure": erasure,
        **{step: verdict[step] for step in RETIRE_STEPS if step in verdict},
        "revise_walk_hop": dropped_endpoint_hop(note.text, written, dropped, settled),
        "reads": {
            step: {
                "triples": [[r["subject"], r["relation"], r["object"]] for r in rows],
                "traverse": nodes,
            }
            for step, (rows, nodes) in reads.items()
        },
    }


def _read_graph(loom: Any, namespace: str, seed: str) -> GraphRead:
    rows = loom._post("facts.list", {"namespace": namespace, "limit": 100})["rows"]
    walk = loom._post("facts.traverse", {"namespace": namespace, "seed_entity": seed})
    # The server reports an entity once, at the first hop that reached it, nearest first.
    return rows, {str(n["entity"]): int(n["hop"]) for n in walk["nodes"]}


def check_retire(notes: list[Note], args: argparse.Namespace) -> dict[str, Any]:
    """Writes each note with two or more relations through `memory.set` in a namespace of its
    own, revises it to a value that states all but its first relation
    (`memory.update_by_id`), deletes it
    (`memory.delete`) and erases the namespace (`erasure.request`), reading the graph after
    each step. The report: the settle time, the server, and one verdict per note and step.
    Each namespace is registered as a bench namespace. A note's last step erases its own,
    and every registered namespace is erased when the check ends, fails or is interrupted."""
    loom = LoomExtractArm(notes, args.loom_url, args.loom_run, args.loom_org)
    loom.load()

    def write(op: str, body: dict[str, Any]) -> Any:
        # The server refuses a write with a retryable 5xx when another write moved the
        # row's head. The report is written after the last note, so one refusal must not
        # end the check.
        return loom._post(op, body, attempts=RETIRE_WRITE_ATTEMPTS)

    results = []
    # The block erases the namespace of a note the check stops inside, before its last step.
    with loom.erasing():
        for note in (n for n in notes if len(n.relations) >= 2):
            namespace, key = f"{args.loom_run}-retire-{note.id}", f"note-{note.id}"
            written, dropped = list(note.relations), [note.relations[0]]
            seed = note.text[note.relations[0].head.start : note.relations[0].head.end]
            reads: dict[str, GraphRead] = {}

            entities = sorted({note.text[e.start : e.end] for e in note.entities})
            set_body = {"namespace": namespace, "memory_key": key, "value": note.text}
            loom.register(namespace)
            wrote = write(
                "memory.set",
                {**set_body, "entities": entities, "relations": stated_facts(note.text, written)},
            )
            reads["set"] = _read_graph(loom, namespace, seed)
            kept = [r for r in written if r not in dropped]
            revised = stated_facts(note.text, kept)
            write(
                "memory.update_by_id",
                {
                    "memory_id": wrote["memory_id"],
                    # A fact stays open while the value repeats its words: the revision rewords.
                    "value": " ".join(f"{h} {t.replace('_', ' ')} {o}." for h, t, o in revised),
                    "relations": revised,
                },
            )
            reads["revise_at_once"] = _read_graph(loom, namespace, seed)
            time.sleep(args.settle_s)
            reads["revise"] = _read_graph(loom, namespace, seed)
            write("memory.delete", {"namespace": namespace, "memory_key": key})
            time.sleep(args.settle_s)
            reads["delete"] = _read_graph(loom, namespace, seed)
            erased = write(
                "erasure.request",
                {
                    "scope_type": "namespace",
                    "scope_value": namespace,
                    "requester": "bench@example.com",
                },
            )
            reads["erase"] = _read_graph(loom, namespace, seed)
            results.append(retire_entry(note, erased.get("status"), reads))
    return {
        "settle_s": args.settle_s,
        "instrument": loom.extra["instrument"],
        "check_retire": results,
    }


def render_retire(results: list[dict[str, Any]]) -> str:
    """A verdict per note and step, and how many notes pass each step. An erasure that
    answered another status than `completed` was still running at the read: its status
    stands in the `erase` cell and the note leaves that step's count."""

    def judged(r: dict[str, Any], step: str) -> bool:
        return step != "erase" or r.get("erasure") == "completed"

    lines = [
        "| note | " + " | ".join(RETIRE_STEPS) + " |",
        "|" + " --- |" * (len(RETIRE_STEPS) + 1),
    ]
    for r in results:
        cells = [
            ("pass" if r[step] else "FAIL") if judged(r, step) else str(r.get("erasure"))
            for step in RETIRE_STEPS
        ]
        lines.append(f"| {r['note']} | " + " | ".join(cells) + " |")
    totals = []
    for step in RETIRE_STEPS:
        counted = [r for r in results if judged(r, step)]
        totals.append(f"{sum(r[step] for r in counted)}/{len(counted)}")
    lines.append("| passing | " + " | ".join(totals) + " |")
    hops = sorted(h for r in results if (h := r.get("revise_walk_hop")) is not None)
    if hops:
        by_hop = ", ".join(f"hop {h}: {hops.count(h)}" for h in dict.fromkeys(hops))
        lines += [
            "",
            f"Notes whose settled walk after the revision reaches the dropped endpoint: {by_hop}",
        ]
    return "\n".join(lines)


ARMS = ("writer", "rules", "spans", "chat", "loom-extract", "loom-stated")


def build_arm(name: str, notes: list[Note], args: argparse.Namespace) -> Any:
    if name == "writer":
        return WriterArm(notes)
    if name == "rules":
        return RulesArm()
    if name == "spans":
        return SpansArm(args.span_model, args.threshold)
    if name == "chat":
        return ChatArm(
            args.chat_base_url, args.chat_model, args.chat_timeout_s, args.chat_token_env
        )
    if name == "loom-extract":
        return LoomExtractArm(
            notes, args.loom_url, args.loom_run, args.loom_org, args.keep_namespaces
        )
    if name == "loom-stated":
        spans = SpansArm(args.span_model, args.threshold)
        return LoomStatedArm(
            notes, args.loom_url, args.loom_run, spans, args.loom_org, args.keep_namespaces
        )
    raise SystemExit(f"unknown arm {name!r}; choose from {', '.join(ARMS)}")


# --------------------------------------------------------------------------- running


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


def _skip_line(note: Note, reason: object) -> str:
    """A note with no answer, as a result lists it under `skipped`."""
    return f"{note.id}: {reason}"[:200]


def run_arm(name: str, notes: list[Note], args: argparse.Namespace) -> dict[str, Any]:
    """Load one arm and score every note; called in the arm's own process."""
    arm = build_arm(name, notes, args)
    started = time.perf_counter()
    try:
        arm.load()
    except ExtractorUnavailable as e:
        return {"arm": name, "available": False, "reason": str(e), "coverage": 0.0}
    load_s = time.perf_counter() - started
    first_s = wall_s = 0.0
    cpu_started = time.process_time()
    answers: list[Extraction | None] = []
    skipped: list[str] = []
    # A Loom arm erases the namespaces it registered when the block exits, after a
    # failure or an interrupt too; the other arms have none.
    with getattr(arm, "erasing", contextlib.nullcontext)():
        for i, note in enumerate(notes):
            t0 = time.perf_counter()
            try:
                answers.append(arm.extract(note.text))
            except NoteSkipped as e:
                answers.append(None)
                skipped.append(_skip_line(note, e))
            took = time.perf_counter() - t0
            wall_s += took
            if i == 0:
                first_s = took
        quality = quality_fields(notes, answers)
        cpu_s = time.process_time() - cpu_started
    out: dict[str, Any] = {"arm": name, "available": True, "version": arm.version}
    out.update(quality)
    out["skipped"] = skipped
    out["notes_per_s"] = round(len(notes) / wall_s, 3) if wall_s else None
    out["cold_start_s"] = round(load_s + first_s, 3)
    # A chat arm's compute is the model server's, not this process's.
    out["cpu_s_per_note"] = round(cpu_s / len(notes), 5) if arm.in_process and notes else None
    out["peak_rss_mb"] = _peak_rss_mb() if arm.in_process else None
    out.update(getattr(arm, "extra", {}))
    return out


def _child_argv(name: str, result_path: str, args: argparse.Namespace) -> list[str]:
    keep = ["--keep-namespaces"] if args.keep_namespaces else []
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        "--arm",
        name,
        "--result-json",
        result_path,
        "--dataset",
        str(args.dataset),
        "--span-model",
        args.span_model,
        "--threshold",
        str(args.threshold),
        "--chat-base-url",
        args.chat_base_url,
        "--chat-model",
        args.chat_model,
        "--chat-timeout-s",
        str(args.chat_timeout_s),
        "--chat-token-env",
        args.chat_token_env,
        "--loom-url",
        args.loom_url,
        "--loom-run",
        args.loom_run,
        "--loom-org",
        args.loom_org,
        *keep,
    ]


def run_arms(names: list[str], args: argparse.Namespace) -> list[dict[str, Any]]:
    """Each arm in a fresh interpreter, so memory and cold start are its own."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for name in names:
            path = str(Path(tmp) / f"{name}.json")
            done = subprocess.run(_child_argv(name, path, args), check=False)
            if done.returncode != 0 or not Path(path).exists():
                raise SystemExit(f"arm {name!r} failed with exit code {done.returncode}")
            results.append(json.loads(Path(path).read_text()))
    return results


# --------------------------------------------------------------------------- rescoring


class NotRescored(ValueError):
    """A run file holds nothing an arm's quality fields can be recomputed from."""


# One arm's stored output read again: the notes it ran on, each note's answer or the
# reason it has none, and the counts that are the arm's own.
Reread = tuple[list[Note], list[Extraction | str], dict[str, Any]]


def _rows(triples: list[list[str]]) -> list[dict[str, Any]]:
    """Stored triples as the `facts.list` rows the parsers read."""
    return [{"subject": s, "relation": r, "object": o} for s, r, o in triples]


def _chat_answers(arm: dict[str, Any], notes: list[Note]) -> Reread:
    """Each stored reply through the reply parser. Replies are stored in the dataset's
    order; one the parser cannot read is a skipped note, as in the run."""
    replies = arm["chat_replies"]
    if len(replies) != len(notes):
        raise NotRescored(f"{len(replies)} stored replies for the {len(notes)} notes of --dataset")
    answers: list[Extraction | str] = []
    for note, reply in zip(notes, replies, strict=True):
        try:
            answers.append(parse_chat_reply(note.text, reply))
        except Exception as e:  # noqa: BLE001 — an unreadable reply skips its note, as in the run
            answers.append(f"{type(e).__name__}: {e}")
    untyped = sum(a.untyped_endpoint_relations for a in answers if isinstance(a, Extraction))
    return notes, answers, {"untyped_endpoint_relations": untyped}


def _loom_extract_answers(arm: dict[str, Any], notes: list[Note]) -> Reread:
    """Each note's stored triples through the triple parser, read against the labels as in
    the run. The run's notes are those with stored triples and those it skipped."""
    triples: dict[str, list[list[str]]] = arm["loom_triples"]
    reasons = dict(line.split(": ", 1) for line in arm.get("skipped") or [] if ": " in line)
    ran = [n for n in notes if n.id in triples or n.id in reasons]
    if not len(ran) == len({*triples, *reasons}) == arm["notes"]:
        raise NotRescored(f"--dataset holds {len(ran)} of the run's {arm['notes']} notes")
    answers: list[Extraction | str] = []
    rejected = {"declared": 0, "rejected": 0, "reversed": 0}
    for note in ran:
        if note.id not in triples:
            answers.append(reasons[note.id])
            continue
        rows = _rows(triples[note.id])
        for k, n in rejected_rows(note, note.entities, rows).items():
            rejected[k] += n
        answers.append(parse_loom_facts(note.text, note.entities, rows))
    return ran, answers, {"loom_rejected": rejected}


def rescore_arm(arm: dict[str, Any], notes: list[Note]) -> dict[str, Any]:
    """An arm's result with the fields its stored raw output decides recomputed: the
    quality fields, the skipped notes and the arm's own counts. Every other field is the
    run's. Raises `NotRescored` for an arm the file holds no such output of."""
    name = arm.get("arm")
    if not arm.get("available"):
        raise NotRescored("the arm was unavailable in the run")
    if name == "loom-stated":
        raise NotRescored(
            "its triples were read against the span model's typed entities, "
            "which the file does not hold"
        )
    if name == "chat" and "chat_replies" in arm:
        ran, answers, own = _chat_answers(arm, notes)
    elif name == "loom-extract" and "loom_triples" in arm:
        ran, answers, own = _loom_extract_answers(arm, notes)
    else:
        raise NotRescored("the file holds no raw output of the arm")
    fresh = quality_fields(ran, [a if isinstance(a, Extraction) else None for a in answers])
    fresh["skipped"] = [
        _skip_line(n, a) for n, a in zip(ran, answers, strict=True) if isinstance(a, str)
    ]
    return {**arm, **fresh, **own}


def rescore(report: dict[str, Any], notes: list[Note]) -> tuple[dict[str, Any], list[str]]:
    """A run file's report recomputed from the raw output it stores, with no model and no
    server: each arm's quality fields from its replies or triples, or a retirement
    report's verdicts from its reads. Measured fields are kept. An arm that cannot be
    rescored is copied unchanged and named, with the reason, in the second value."""
    if "check_retire" in report:
        by_id = {n.id: n for n in notes}
        entries = []
        for stored in report["check_retire"]:
            if stored["note"] not in by_id:
                raise SystemExit(f"note {stored['note']!r} of the run file is not in --dataset")
            reads: dict[str, GraphRead] = {
                step: (_rows(read["triples"]), read["traverse"])
                for step, read in stored["reads"].items()
            }
            entries.append(retire_entry(by_id[stored["note"]], stored.get("erasure"), reads))
        return {**report, "check_retire": entries}, []
    arms: list[dict[str, Any]] = []
    copied: list[str] = []
    for arm in report["arms"]:
        try:
            arms.append(rescore_arm(arm, notes))
        except NotRescored as e:
            arms.append(arm)
            copied.append(f"{arm.get('arm')}: {e}")
    return {**report, "arms": arms}, copied


# --------------------------------------------------------------------------- report


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if not isinstance(value, float):
        return str(value)
    if value > 1:
        return f"{value:,.1f}"
    return f"{value:.3f}" if value >= 0.001 or value == 0 else f"{value:.1e}"


_COLUMNS = (
    ("arm", "arm"),
    ("coverage", "coverage"),
    ("entity P", "entity_precision"),
    ("entity R", "entity_recall"),
    ("span acc", "span_accuracy"),
    ("rel P", "relation_precision"),
    ("rel R", "relation_recall"),
    ("wrong dir", "wrong_direction"),
    ("fixes/note", "corrections_per_note"),
    ("notes/s", "notes_per_s"),
    ("cpu s/note", "cpu_s_per_note"),
    ("cold start s", "cold_start_s"),
    ("peak MB", "peak_rss_mb"),
)


def render_report(results: list[dict[str, Any]]) -> str:
    lines = [
        "| " + " | ".join(title for title, _ in _COLUMNS) + " |",
        "|" + " --- |" * len(_COLUMNS),
    ]
    for r in results:
        if not r["available"]:
            lines.append(f"| {r['arm']} | 0 | unavailable: {r['reason'][:120]} |")
            continue
        lines.append("| " + " | ".join(_cell(r.get(key)) for _, key in _COLUMNS) + " |")
    lines += ["", "Relation false positives by category:", ""]
    lines += ["| arm | " + " | ".join(CATEGORIES) + " |", "|" + " --- |" * (len(CATEGORIES) + 1)]
    for r in results:
        if r["available"]:
            cells = [
                _cell(r["by_category"].get(c, {}).get("relation_false_positives"))
                for c in CATEGORIES
            ]
            lines.append(f"| {r['arm']} | " + " | ".join(cells) + " |")
    lines += ["", "Denied relations extracted (wrong graph edges), by wording:", ""]
    lines += [
        "| arm | " + " | ".join(NEGATION_FORMS) + " |",
        "|" + " --- |" * (len(NEGATION_FORMS) + 1),
    ]
    for r in results:
        if r["available"]:
            cells = [_cell(r["denied_relations_extracted"].get(f)) for f in NEGATION_FORMS]
            lines.append(f"| {r['arm']} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def hardware() -> dict[str, Any]:
    return {
        "machine": platform.machine(),
        "system": platform.platform(),
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
    }


def dataset_name(path: Path) -> str:
    """A dataset as a run file names it: by its path in the repository when it is inside
    it, so the file does not hold the directory the repository is checked out in."""
    root, resolved = Path(__file__).resolve().parent.parent, path.resolve()
    return str(resolved.relative_to(root)) if resolved.is_relative_to(root) else str(path)


def _save(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", type=Path, default=FIXTURE)
    parser.add_argument("--arms", default="writer,rules")
    parser.add_argument("--span-model", default="fastino/gliner2-base-v1")
    parser.add_argument("--threshold", type=float, default=0.5)
    parser.add_argument("--chat-base-url", default="http://localhost:11434/v1")
    parser.add_argument("--chat-model", default="")
    parser.add_argument("--chat-timeout-s", type=float, default=120.0)
    parser.add_argument(
        "--chat-token-env",
        default="",
        help="variable holding a bearer token for --chat-base-url; none is sent by default",
    )
    parser.add_argument(
        "--loom-url",
        default="http://localhost:7777",
        help="the Loom server of a Loom arm; its token is read from LOOM_API_KEY",
    )
    parser.add_argument("--loom-org", default="default", help="org a Loom arm writes to")
    parser.add_argument(
        "--loom-run",
        default=f"bench-lre-{int(time.time())}",
        help="namespace prefix of a Loom arm; one registered bench namespace per note, "
        "erased when the arm ends",
    )
    parser.add_argument(
        "--keep-namespaces",
        action="store_true",
        help="keep a Loom arm's namespaces after the run; --check-retire erases its own",
    )
    parser.add_argument("--out", type=Path, help="write the results as JSON")
    parser.add_argument("--write-fixture", action="store_true", help="regenerate --dataset")
    parser.add_argument(
        "--check-retire",
        action="store_true",
        help="write, revise, delete and erase each note with 2+ relations on --loom-url",
    )
    parser.add_argument("--settle-s", type=float, default=5.0, help="wait before a settled read")
    parser.add_argument(
        "--rescore",
        type=Path,
        metavar="FILE",
        help="recompute a run file's quality fields, or a retirement file's verdicts, from "
        "the raw output it stores, against --dataset; no model, no server",
    )
    parser.add_argument("--arm", help=argparse.SUPPRESS)
    parser.add_argument("--result-json", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.rescore:
        report, copied = rescore(json.loads(args.rescore.read_text()), load_notes(args.dataset))
        if "check_retire" in report:
            print(render_retire(report["check_retire"]))
        else:
            print(render_report(report["arms"]))
        if copied:
            print("\n" + "\n".join(f"copied unchanged: {line}" for line in copied))
        if args.out:
            _save(args.out, report)
            print(f"\n-> {args.out}")
        return 0
    if args.check_retire:
        report = check_retire(load_notes(args.dataset), args)
        print(render_retire(report["check_retire"]))
        if args.out:
            _save(args.out, report)
        return 0
    if args.write_fixture:
        print(f"wrote {write_fixture(args.dataset)} notes -> {args.dataset}")
        return 0
    if args.arm:
        result = run_arm(args.arm, load_notes(args.dataset), args)
        Path(args.result_json).write_text(json.dumps(result))
        return 0
    results = run_arms([a.strip() for a in args.arms.split(",") if a.strip()], args)
    print(render_report(results))
    if args.out:
        report = {"dataset": dataset_name(args.dataset), "hardware": hardware(), "arms": results}
        _save(args.out, report)
        print(f"\n-> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

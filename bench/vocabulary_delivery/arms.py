"""The fixture and the four arms: what each registers and how each question is served.

- `off`: a memories-only namespace, the plugin's vocabulary on. The plugin's recall;
  with no manifest it must deliver nothing and ask nothing.
- `on`: memories and vocabulary, the plugin's vocabulary on. The local match, the
  recall pack's vocabulary decision where the recall runs, and the file block.
- `dump`: the `on` namespace, the plugin's vocabulary off. The recall plus every
  entry's line on every prompt, unbudgeted: the token ceiling.
- `matched`: a memories-only namespace, as `off`, with the recall's `token_budget`
  raised by the vocabulary tokens `on` spent on the question, its character cap by four
  times that, and its `top_k` by the memories those tokens fit at the fixture's mean
  memory size, so the added budget can be filled: more tokens of plain recall, the
  control for "the right tokens".

`matched` reads its own memories-only namespace, so the `off` namespace receives only the
`off` arm's requests and its packs stay comparable with the reference namespaces'
(`live.py`). Each question is a session of its own, written from its arm's startup pack,
so a term one question was told is never held by the next.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from bench.vocabulary_delivery.scoring import (
    COST_MATCH_BYTES,
    COST_PATHS_BYTES,
    FLAGGED,
    DriftStep,
    Entry,
    Event,
    HookCost,
    PackPair,
    Question,
    Session,
)
from server.identity.domain.vocabulary_render import HEAD, shown_tokens

FIXTURE = Path(__file__).resolve().parent / "fixture"

STRATA = (
    "description",
    "ambiguous",
    "code_location",
    "file_read",
    "transitive",
    "common_word",
    "incidental",
    "governed",
)
# The recall outcomes the driver forces on a governed question's pack.
GOVERNED_OUTCOMES = ("printed", "abstained", "below_min_conf")
DRIFT_LANES = ("python", "go", "sql", "proto", "prisma", "graphql", "markdown")
DRIFT_EXPECT = ("quiet", "changed", "renamed", "missing", "unresolved")
ENTRY_FIELDS = {
    "kind",
    "name",
    "description",
    "usage_notes",
    "aliases",
    "code_refs",
    "transitive",
    "status",
}
# Namespaces a run starts, by role, each named by a suffix of three letters: the arms'
# three, the references the `off` packs are compared with, and the drift lane's. A pack's
# counts include its namespace's name, so names of one length keep them comparable.
ROLES = {"off": "off", "on": "voc", "match": "mat", "none": "nil", "bare": "bar", "drift": "dri"}


class FixtureError(ValueError):
    pass


@dataclass(frozen=True)
class Fixture:
    entries: list[dict[str, Any]]
    memories: list[dict[str, Any]]
    questions: list[Question]
    drift: list[dict[str, Any]]
    repo: Path

    @property
    def by_id(self) -> dict[str, Entry]:
        return {entry_id(e): Entry(entry_id(e), e["name"], e["usage_notes"]) for e in self.entries}

    @property
    def by_question(self) -> dict[str, Question]:
        return {q.id: q for q in self.questions}


def entry_id(e: Mapping[str, Any]) -> str:
    return f"{e['kind']}/{e['name']}"


def _jsonl(path: Path) -> list[dict[str, Any]]:
    """The rows of a fixture JSONL file, after its `//` provenance lines, which it must
    have."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("//"):
        raise FixtureError(f"{path.name}: opens with no // provenance line")
    rows = []
    for n, line in enumerate(lines, 1):
        if not line.strip() or line.startswith("//"):
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as e:
            raise FixtureError(f"{path.name}:{n}: {e}") from e
        if not isinstance(row, dict):
            raise FixtureError(f"{path.name}:{n}: not an object")
        rows.append(row)
    return rows


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise FixtureError(message)


def _strs(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def load_fixture(root: Path = FIXTURE) -> Fixture:
    """Read and check the fixture against its shapes (`fixture/` files' headers)."""
    entries = json.loads((root / "vocabulary.json").read_text(encoding="utf-8"))
    memories = json.loads((root / "memories.json").read_text(encoding="utf-8"))
    _require(isinstance(entries, list) and bool(entries), "vocabulary.json: no list of entries")
    _require(isinstance(memories, list) and bool(memories), "memories.json: no list of rows")
    repo = root / "repo"
    for e in entries:
        _require(isinstance(e, dict) and set(e) == ENTRY_FIELDS, f"entry fields: {e}")
        _require(e["kind"] in ("entity_type", "relation_verb", "attribute"), f"kind: {e}")
        for k in ("name", "description", "usage_notes"):
            _require(isinstance(e[k], str) and bool(e[k].strip()), f"{k}: {e['name']}")
        _require(_strs(e["aliases"]) or e["aliases"] == [], f"aliases: {e['name']}")
        _require(_strs(e["code_refs"]) or e["code_refs"] == [], f"code_refs: {e['name']}")
        _require(e["transitive"] in (None, True, False), f"transitive: {e['name']}")
        _require(e["status"] == "accepted", f"status: {e['name']}")
        for ref in e["code_refs"]:
            _require((repo / ref.split("#")[0]).is_file(), f"ref to no file: {ref}")
    ids = {entry_id(e) for e in entries}
    _require(len(ids) == len(entries), "two entries share an id")
    for m in memories:
        _require(isinstance(m, dict) and set(m) == {"key", "value", "relations"}, f"memory: {m}")
        _require(isinstance(m["key"], str) and bool(m["key"]), f"memory key: {m}")
        for r in m["relations"]:
            _require(set(r) == {"subject", "relation", "object"}, f"relation: {r}")
    questions = [_question(row, ids, repo) for row in _jsonl(root / "questions.jsonl")]
    _require(len({q.id for q in questions}) == len(questions), "two questions share an id")
    ambiguous = sum(q.stratum == "ambiguous" for q in questions)
    _require(ambiguous >= 20, f"{ambiguous} ambiguous questions, fewer than 20")
    drift = _jsonl(root / "drift.jsonl")
    for case in drift:
        _drift_case(case, repo)
    _require(len({c["id"] for c in drift}) == len(drift), "two drift cases share an id")
    for lane in DRIFT_LANES:
        n = sum(c["lane"] == lane for c in drift)
        _require(n >= 5, f"drift lane {lane}: {n} cases, fewer than 5")
    return Fixture(entries, memories, questions, drift, repo)


def _question(row: dict[str, Any], ids: set[str], repo: Path) -> Question:
    known = {"id", "stratum", "prompt", "file", "gold", "gold_refs", "wrong_sense", "expect_none"}
    _require(set(row) <= known and {"id", "stratum", "prompt"} <= set(row), f"question: {row}")
    q = Question(
        id=row["id"],
        stratum=row["stratum"],
        prompt=row["prompt"],
        gold=tuple(row.get("gold", [])),
        gold_refs=tuple(row.get("gold_refs", [])),
        file=row.get("file", ""),
        wrong_sense=row.get("wrong_sense", ""),
        expect_none=bool(row.get("expect_none", False)),
    )
    _require(q.stratum in STRATA, f"{q.id}: stratum {q.stratum}")
    _require(all(g in ids for g in q.gold), f"{q.id}: gold names no entry")
    _require(not q.wrong_sense or q.wrong_sense in ids, f"{q.id}: wrong_sense names no entry")
    _require(q.expect_none == (not q.gold), f"{q.id}: expect_none and gold disagree")
    _require(not q.file or (repo / q.file).is_file(), f"{q.id}: no file {q.file}")
    _require(q.stratum != "file_read" or bool(q.file), f"{q.id}: a file read names no file")
    return q


def _edit_ok(edit: Any) -> bool:
    if not isinstance(edit, dict):
        return False
    if set(edit) == {"path", "find", "replace"}:
        return all(isinstance(edit[k], str) for k in edit) and bool(edit["find"])
    if set(edit) == {"rename"}:
        return _strs(edit["rename"]) and len(edit["rename"]) == 2
    return set(edit) == {"delete"} and isinstance(edit["delete"], str)


def _drift_case(case: dict[str, Any], repo: Path) -> None:
    cid = case.get("id")
    _require(case.get("lane") in DRIFT_LANES, f"drift {cid}: lane")
    _require(isinstance(case.get("ref"), str), f"drift {cid}: ref")
    _require((repo / case["ref"].split("#")[0]).is_file(), f"drift {cid}: ref to no file")
    if "steps" in case:
        _require(set(case) == {"id", "lane", "ref", "steps"}, f"drift {cid}: fields")
        confirms = 0
        for step in case["steps"]:
            if step == {"confirm": True}:
                confirms += 1
                continue
            _require(set(step) <= {"edit", "expect", "members_before"}, f"drift {cid}: step")
            _require(_edit_ok(step.get("edit")), f"drift {cid}: step edit")
            _require(step.get("expect") in DRIFT_EXPECT, f"drift {cid}: step expect")
            _require(_strs(step.get("members_before", ["x"])), f"drift {cid}: members_before")
        _require(confirms == 1, f"drift {cid}: a confirm case confirms once")
    else:
        _require(set(case) == {"id", "lane", "ref", "edit", "expect"}, f"drift {cid}: fields")
        _require(_edit_ok(case["edit"]), f"drift {cid}: edit")
        _require(case["expect"] in DRIFT_EXPECT, f"drift {cid}: expect")


# --- arms ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Arm:
    name: str
    namespace: str  # the role of the namespace it reads (ROLES)
    vocabulary: bool  # the plugin's vocabulary switch
    dump: bool = False
    matched: bool = False


ARMS: dict[str, Arm] = {
    "off": Arm("off", "off", vocabulary=True),
    "on": Arm("on", "on", vocabulary=True),
    "dump": Arm("dump", "on", vocabulary=False, dump=True),
    "matched": Arm("matched", "match", vocabulary=True, matched=True),
}


def arm_order(repeat: int) -> list[str]:
    """The arms of one repeat: `off, on, dump` on an even repeat and reversed on an odd
    one, so neither side of a pair always runs first. `matched` follows `on`, whose
    tokens it is given."""
    base = ["off", "on", "dump"] if repeat % 2 == 0 else ["dump", "on", "off"]
    at = base.index("on") + 1
    return [*base[:at], "matched", *base[at:]]


def namespace_names(run: str) -> dict[str, str]:
    return {role: f"bench-vocab-{run}-{suffix}" for role, suffix in ROLES.items()}


def ontology_bodies(
    org: str, namespace: str, entries: Sequence[Mapping[str, Any]], repo: str, *, bare: bool = False
) -> list[dict[str, Any]]:
    """The `namespace.register_ontology` bodies of the fixture's entries, each ref under
    `repo`. `bare`: no notes and no refs, so no entry is delivered."""
    out = []
    for e in entries:
        body: dict[str, Any] = {
            "org": org,
            "namespace": namespace,
            "kind": e["kind"],
            "name": e["name"],
            "description": e["description"],
            "usage_notes": "" if bare else e["usage_notes"],
            "code_refs": [] if bare else [f"{repo}:{ref}" for ref in e["code_refs"]],
            "status": e["status"],
        }
        if e["aliases"]:
            body["aliases"] = e["aliases"]
        if e["transitive"] is not None:
            body["transitive"] = e["transitive"]
        out.append(body)
    return out


def memory_tokens(memories: Sequence[Mapping[str, Any]]) -> float:
    """The fixture's mean memory in tokens as the server counts them: its key and value.
    The recall prints more around each, so this errs on the small side, and a `top_k`
    raised by it never stops the recall before its budget does."""
    sizes = []
    for m in memories:
        value = m["value"] if isinstance(m["value"], str) else json.dumps(m["value"])
        sizes.append(shown_tokens(f"{m['key']} {value}"))
    return sum(sizes) / len(sizes)


def memory_bodies(
    org: str, namespace: str, memories: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The `memory.set` bodies of the fixture's rows, relations as the wire's triples. The
    governed definition is written at agent `-`, where `memory.promote` reads it."""
    out = []
    for m in memories:
        definition = str(m["key"]).startswith("definition/")
        body: dict[str, Any] = {
            "org": org,
            "namespace": namespace,
            "agent": "-" if definition else "bench",
            "memory_key": m["key"],
            "value": m["value"],
        }
        if definition:
            body["memory_type"] = "definition"
        if m["relations"]:
            body["relations"] = [[r["subject"], r["relation"], r["object"]] for r in m["relations"]]
        out.append(body)
    return out


# --- serving -----------------------------------------------------------------------


class Driver(Protocol):
    """The plugin driver (`live.PluginDriver`): each method replays one hook event through
    the plugin's own functions and asks `call` for every server answer."""

    def start(self, key: str, *, scope: dict[str, Any], vocabulary: bool, call: Call) -> Any: ...

    def prompt(self, event: dict[str, Any], call: Call) -> dict[str, Any]: ...

    def file(self, event: dict[str, Any], call: Call) -> dict[str, Any]: ...


# (op, body) -> the server's answer, or None when the request failed.
Call = Callable[[str, dict[str, Any]], Any]


@dataclass
class Served:
    events: list[Event] = field(default_factory=list)
    sessions: list[Session] = field(default_factory=list)


def question_runs(q: Question) -> Iterator[str]:
    """The recall outcomes a question is served under: a governed one under each the
    driver forces, any other as the server answers."""
    yield from GOVERNED_OUTCOMES if q.stratum == "governed" else ("",)


def dump_block(lines: Sequence[str]) -> str:
    """A block of `lines` under the label and lead, as the server joins one."""
    return HEAD + "".join(f"\n- {ln}" for ln in lines) if lines else ""


def vocabulary_section(answer: Any) -> str:
    """The rendered `vocabulary` block of a pack answer, or ''."""
    blocks = answer.get("blocks") if isinstance(answer, dict) else None
    for b in blocks or []:
        if isinstance(b, dict) and b.get("section") == "vocabulary":
            return str(b.get("rendered") or "")
    return ""


def serve(
    fixture: Fixture,
    driver: Driver,
    *,
    repeats: int,
    scopes: Mapping[str, dict[str, Any]],
    call_for: Callable[[str], Call],
    errors: list[str],
    dump_lines: Sequence[str],
    repo_ids: Sequence[str],
    complete: bool,
) -> Served:
    """Serve every question in every arm, `repeats` times, arms in `arm_order`.
    `scopes`: the plugin's scope per namespace role; `call_for(arm)`: the server call of
    that arm's requests; `errors`: where the calls record their failures, read here to
    mark an event; `dump_lines`: every entry's line, from the `on` namespace's manifest;
    `repo_ids`: the repository ids the file hook reads paths under; `complete`: the `on`
    manifest is within its caps. A session start that failed marks every event of its
    sessions: they ran without the manifest the arm is measured with."""
    out = Served()
    per_memory = memory_tokens(fixture.memories)
    for repeat in range(repeats):
        on_tokens: dict[str, int] = {}
        for name in arm_order(repeat):
            arm = ARMS[name]
            call = call_for(name)
            key = f"{name}-{repeat}"
            scope = scopes[arm.namespace]
            print(f"serving {name}, repeat {repeat + 1} of {repeats}", file=sys.stderr)
            before = len(errors)
            answer = driver.start(key, scope=scope, vocabulary=arm.vocabulary, call=call)
            start_error = _first_new(errors, before)
            out.sessions.append(Session(name, repeat, vocabulary_section(answer), start_error))
            for q in fixture.questions:
                for outcome in question_runs(q):
                    qkey = f"{q.id}@{outcome}" if outcome else q.id
                    extra = on_tokens.get(qkey, 0) if arm.matched else 0
                    before = len(errors)
                    event = _serve_one(
                        driver,
                        call,
                        arm=arm,
                        repeat=repeat,
                        start=key,
                        scope=scope,
                        q=q,
                        outcome=outcome,
                        extra=extra,
                        top_k_extra=math.ceil(extra / per_memory),
                        dump=dump_block(dump_lines) if arm.dump else "",
                        repo_ids=repo_ids,
                        complete=(complete and not start_error) if name == "on" else True,
                    )
                    if error := _first_new(errors, before) or start_error:
                        event = replace(event, error=error)
                    out.events.append(event)
                    if name == "on":
                        on_tokens[qkey] = shown_tokens(event.vocabulary) + shown_tokens(
                            event.file_vocabulary
                        )
    return out


def _first_new(errors: Sequence[str], before: int) -> str:
    """The first error recorded since `errors` held `before`, or ''."""
    return errors[before] if len(errors) > before else ""


def _serve_one(
    driver: Driver,
    call: Call,
    *,
    arm: Arm,
    repeat: int,
    start: str,
    scope: dict[str, Any],
    q: Question,
    outcome: str,
    extra: int,
    top_k_extra: int,
    dump: str,
    repo_ids: Sequence[str],
    complete: bool,
) -> Event:
    session = f"{arm.name}-{repeat}-{q.id}-{outcome or 'as-answered'}"
    said = driver.prompt(
        {
            "session": session,
            "start": start,
            "scope": scope,
            "prompt": q.prompt,
            "outcome": outcome,
            "extra": extra,
            "top_k_extra": top_k_extra,
        },
        call,
    )
    read = (
        driver.file(
            {"session": session, "start": start, "path": q.file, "repo_ids": list(repo_ids)}, call
        )
        if q.file
        else {}
    )
    return Event(
        arm=arm.name,
        repeat=repeat,
        question=q.id,
        outcome=outcome,
        vocabulary=dump or str(said.get("vocabulary") or ""),
        recall=str(said.get("recall") or ""),
        file_vocabulary="" if dump else str(read.get("vocabulary") or ""),
        requests=int(said.get("requests") or 0),
        body_fields=tuple(said.get("body_fields") or ()),
        complete=complete,
    )


# --- the dry tier -------------------------------------------------------------------


def synthetic_line(e: Mapping[str, Any], *, code: bool = True) -> str:
    """A line in the server's shape, for the dry tier."""
    text = f"{e['name']} — {e['description']} Notes: {e['usage_notes']}"
    if code and e["code_refs"]:
        text += " Code: " + ", ".join(e["code_refs"][:3])
    return text


def dry(fixture: Fixture, repeats: int) -> tuple[Served, list[PackPair], HookCost, list[DriftStep]]:
    """Synthetic results that pass every gate: `on` is told each question's terms and
    each file's, `dump` every line, `off` and `matched` nothing; every reference pack
    equals its `off` pack; the drift lane reads each expected state, a flagged one on
    the worklist."""
    by_id = {entry_id(e): e for e in fixture.entries}
    lines = [synthetic_line(e) for e in fixture.entries]
    out = Served()
    for repeat in range(repeats):
        for name in arm_order(repeat):
            index = "Team vocabulary\n" + ", ".join(e["name"] for e in fixture.entries[:6])
            out.sessions.append(Session(name, repeat, index if name == "on" else ""))
            for q in fixture.questions:
                for outcome in question_runs(q):
                    told = [synthetic_line(by_id[g]) for g in q.gold if not q.file]
                    in_file = [synthetic_line(by_id[g], code=False) for g in q.gold if q.file]
                    out.events.append(
                        Event(
                            arm=name,
                            repeat=repeat,
                            question=q.id,
                            outcome=outcome,
                            vocabulary=dump_block(lines)
                            if name == "dump"
                            else dump_block(told)
                            if name == "on"
                            else "",
                            recall="Loom recall for this prompt:\n- a recalled row",
                            file_vocabulary=dump_block(in_file) if name == "on" else "",
                        )
                    )
    pack = json.dumps({"rendered": "<memories>\n- a row\n</memories>", "blocks": []})
    pairs = [
        PackPair(f"off repeat {r} startup", ref, pack, pack, "<memories>", "<memories>")
        for r in range(repeats)
        for ref in ("none", "bare")
    ]
    cost = HookCost(4.0, 0.3, 1.5, COST_MATCH_BYTES, COST_PATHS_BYTES)
    steps = [
        DriftStep(
            s.case,
            s.lane,
            s.expect,
            "current" if s.expect == "quiet" else s.expect,
            after_confirm=s.after_confirm,
            worklisted=s.expect in FLAGGED,
        )
        for s in planned_steps(fixture.drift)
    ]
    return out, pairs, cost, steps


@dataclass(frozen=True)
class PlannedStep:
    """One edit of the drift lane, as `drift.py` runs it."""

    case: str  # the case id, `#<n>` after it for a step of a confirm case
    lane: str
    ref: str
    edit: dict[str, Any]
    expect: str
    members_before: tuple[str, ...] = ()
    after_confirm: bool = False
    confirm_before: bool = False  # confirm the ref before this edit


def planned_steps(cases: Sequence[Mapping[str, Any]]) -> list[PlannedStep]:
    """The drift cases as one list of edits, a confirm case's steps in order, each step
    scored as a case of its own."""
    out = []
    for c in cases:
        if "steps" not in c:
            out.append(PlannedStep(c["id"], c["lane"], c["ref"], c["edit"], c["expect"]))
            continue
        confirmed = pending = False
        for n, step in enumerate(c["steps"], 1):
            if step.get("confirm"):
                confirmed = pending = True
                continue
            out.append(
                PlannedStep(
                    f"{c['id']}#{n}",
                    c["lane"],
                    c["ref"],
                    step["edit"],
                    step["expect"],
                    tuple(step.get("members_before", ())),
                    after_confirm=confirmed,
                    confirm_before=pending,
                )
            )
            pending = False
    return out


def strip_vocabulary_fields(body: Mapping[str, Any]) -> dict[str, Any]:
    """A pack body as a plugin without the vocabulary feature sends it."""
    fields = ("include_vocabulary", "vocabulary_seen", "vocabulary_query", "vocabulary_manifest")
    return {k: v for k, v in body.items() if k not in fields}


def normalized(text: str, namespace: str) -> str:
    """A pack's text with its namespace's name written as one placeholder."""
    return text.replace(namespace, "{namespace}")

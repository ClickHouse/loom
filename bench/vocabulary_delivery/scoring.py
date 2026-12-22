"""The pure core of the vocabulary delivery bench: the metrics over what each arm showed
the agent, and the gates over a run. No I/O: `arms.py` and `live.py` fill the records,
`__main__.py` prints the gates and sets the exit code.

Budgets are counted as the server counts them (`vocabulary_render.shown_tokens`: a
quarter of the length once `<` and `>` are escaped), so a gate reads the same number the
pack trimmed to. The `tokens` metric is the model's count (`count_tokens`: o200k when
tiktoken is installed).
"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bench.bootstrap import paired_bootstrap
from bench.code_shunt_tokens import count_tokens
from server.identity.domain.vocabulary_render import (
    FILE_ENTRIES,
    INDEX_TOKENS,
    LINE_TOKENS_MAX,
    shown_tokens,
)

# The prompt block's budget: `vocabulary_section_tokens`' default, label and lead included.
PROMPT_TOKENS = 250
# The median file line over the fixture.
MEDIAN_LINE_TOKENS = 80
# `on` must reach this share of the ambiguous questions' terms, `off` at most the second.
REACHED_ON = 0.9
REACHED_OFF = 0.05
# The hook cost check's manifest: the plugin's two session files at their caps. The match
# file holds the manifest's keys and lines (256 and 128 KiB) and the paths file its paths
# (128 KiB), as docs/architecture/team-vocabulary.md#the-manifest bounds them. A file the
# driver wrote more than 5% under its cap fails the gate: the CPU read on it is not the
# hooks' worst case.
COST_MATCH_BYTES = (256 + 128) * 1024
COST_PATHS_BYTES = 128 * 1024
COST_BYTES_SHARE = 0.95
# The hooks' CPU per call (milliseconds) is targeted at 10 to parse the match file at its
# cap, 1 to match a 2,000-character prompt, and 4 to parse the paths file at its cap and
# render one file's block. The gate allows twice each, for a shared machine's noise.
PROMPT_PARSE_MS = 20.0
MATCH_MS = 2.0
FILE_MS = 8.0
# The drift lane's floors.
DRIFT_PRECISION = 0.8
DRIFT_RECALL = 0.9

ARMS = ("off", "on", "dump", "matched")
FLAGGED = frozenset({"changed", "renamed", "missing"})
# The state of a small definition renamed to an unrelated name, which flags nothing: the
# follow cannot tell that rename from a removal beside an addition
UNRESOLVED = "unresolved"
# A gate prints at most this many receipts, then how many more there were.
RECEIPTS_SHOWN = 10


@dataclass(frozen=True)
class Entry:
    id: str  # "<kind>/<name>", as the manifest and `vocabulary_seen` name it
    name: str
    notes: str


@dataclass(frozen=True)
class Question:
    id: str
    stratum: str
    prompt: str
    gold: tuple[str, ...] = ()
    gold_refs: tuple[str, ...] = ()
    file: str = ""
    wrong_sense: str = ""
    expect_none: bool = False


@dataclass(frozen=True)
class Event:
    """One question served in one arm on one repeat: what the hooks printed and asked."""

    arm: str
    repeat: int
    question: str  # the question's id
    outcome: str = ""  # a governed question's forced recall outcome
    vocabulary: str = ""  # the prompt hook's vocabulary block
    recall: str = ""  # the recall text printed beside it
    file_vocabulary: str = ""  # the file hook's block for the question's file
    requests: int = 0  # namespace.try_ontology calls the plugin would have made
    body_fields: tuple[str, ...] = ()  # vocabulary fields the recall body carried
    complete: bool = True  # the session started and its manifest was within its caps
    error: str = ""  # a request that failed: counted apart from misses

    @property
    def key(self) -> str:
        return f"{self.question}@{self.outcome}" if self.outcome else self.question

    @property
    def text(self) -> str:
        """What the agent read, joined as the hooks print it."""
        return "\n\n".join(t for t in (self.vocabulary, self.recall, self.file_vocabulary) if t)

    @property
    def label(self) -> str:
        return f"{self.arm} repeat {self.repeat} {self.key}"


@dataclass(frozen=True)
class Session:
    """A session start: the startup pack's vocabulary index, or the request error that
    left the session without it."""

    arm: str
    repeat: int
    index: str
    error: str = ""


@dataclass(frozen=True)
class PackPair:
    """An `off` pack and the same request on a reference namespace, the namespace names
    replaced by one placeholder. `error`: why the two were not compared (the `off`
    request or the reference's failed)."""

    label: str
    # "none": no vocabulary and no vocabulary field; "bare": entries without notes or refs
    reference: str
    off_json: str = ""
    ref_json: str = ""
    off_rendered: str = ""
    ref_rendered: str = ""
    error: str = ""


@dataclass(frozen=True)
class HookCost:
    prompt_parse_ms: float
    match_ms: float
    file_ms: float
    match_bytes: int
    paths_bytes: int


@dataclass(frozen=True)
class DriftStep:
    """One edit of the drift lane and the state the ref read after the worker's pass."""

    case: str
    lane: str
    expect: str  # quiet, changed, renamed, missing or unresolved
    state: str
    members_missing: tuple[str, ...] = ()  # names of its `members_before` the ref did not list
    listed: tuple[str, ...] = ()  # the members the ref listed at its confirmed commit
    after_confirm: bool = False  # a step of a confirm case after its confirm
    worklisted: bool = False  # the namespace's worklist listed the entry as a `stale_term`
    error: str = ""

    @property
    def flagged(self) -> bool:
        return self.state in FLAGGED

    @property
    def hit(self) -> bool:
        """The state expected: a flag where one was, unresolved where that was."""
        if self.expect == UNRESOLVED:
            return self.state == UNRESOLVED
        return self.flagged and self.expect in FLAGGED


@dataclass(frozen=True)
class Gate:
    name: str
    passed: bool
    detail: str
    receipts: tuple[str, ...] = ()

    def lines(self) -> list[str]:
        out = [f"{'PASS' if self.passed else 'FAIL'} {self.name}: {self.detail}"]
        out += [f"    {r}" for r in self.receipts[:RECEIPTS_SHOWN]]
        if len(self.receipts) > RECEIPTS_SHOWN:
            out.append(f"    and {len(self.receipts) - RECEIPTS_SHOWN} more")
        return out


# --- metrics -----------------------------------------------------------------------


def flat(text: str) -> str:
    """`text` with its whitespace folded, as a line prints notes."""
    return " ".join(text.split())


def reached(e: Event, q: Question, entries: Mapping[str, Entry]) -> float | None:
    """The share of the question's terms whose name and notes, or one of the question's
    gold refs, the agent read verbatim; None for a question with no term."""
    if not q.gold:
        return None
    text = e.text
    by_ref = any(ref in text for ref in q.gold_refs)
    hits = sum(
        1 for g in q.gold if by_ref or (entries[g].name in text and flat(entries[g].notes) in text)
    )
    return hits / len(q.gold)


def wrong_sense(e: Event, q: Question, entries: Mapping[str, Entry]) -> int | None:
    """1 when the other sense's line was read and none of the question's own notes."""
    if not q.wrong_sense:
        return None
    text = e.text
    wrong = entries[q.wrong_sense]
    other = wrong.name in text and flat(wrong.notes) in text
    own = any(flat(entries[g].notes) in text for g in q.gold)
    return int(other and not own)


def false_trigger(e: Event, q: Question) -> int | None:
    """1 when a question that names no term got a vocabulary line."""
    if not q.expect_none:
        return None
    return int(bool(e.vocabulary or e.file_vocabulary))


def vocabulary_tokens(e: Event) -> int:
    return sum(count_tokens(t) for t in (e.vocabulary, e.file_vocabulary) if t)


def context_tokens(e: Event) -> int:
    return count_tokens(e.text) if e.text else 0


def block_lines(block: str) -> list[str]:
    """A block's entry lines, without their `- ` and without the label and lead."""
    return [ln[2:] for ln in block.split("\n") if ln.startswith("- ")]


def _mean(values: Iterable[float | int | None]) -> float | None:
    xs = [float(v) for v in values if v is not None]
    return sum(xs) / len(xs) if xs else None


def summary(
    events: Sequence[Event], questions: Mapping[str, Question], entries: Mapping[str, Entry]
) -> dict[str, Any]:
    """Per arm, overall and per stratum: reached, wrong_sense, false_trigger, tokens and
    requests, request errors apart."""
    out: dict[str, Any] = {}
    for arm in ARMS:
        rows = [e for e in events if e.arm == arm]
        if not rows:
            continue
        ok = [e for e in rows if not e.error]
        strata: dict[str, list[Event]] = defaultdict(list)
        for e in ok:
            strata[questions[e.question].stratum].append(e)
        vocab = sum(vocabulary_tokens(e) for e in ok)
        context = sum(context_tokens(e) for e in ok)
        hits = sum(reached(e, questions[e.question], entries) or 0.0 for e in ok)
        out[arm] = {
            "events": len(rows),
            "errors": len(rows) - len(ok),
            "requests": sum(e.requests for e in ok),
            "vocabulary_tokens": vocab,
            "context_tokens": context,
            "tokens_per_reached": round(vocab / hits, 1) if hits else None,
            "context_tokens_per_reached": round(context / hits, 1) if hits else None,
            "strata": {s: _metrics(strata[s], questions, entries) for s in sorted(strata)},
        }
    return out


def _metrics(
    rows: Sequence[Event], questions: Mapping[str, Question], entries: Mapping[str, Entry]
) -> dict[str, Any]:
    def r(v: float | None) -> float | None:
        return None if v is None else round(v, 3)

    return {
        "n": len(rows),
        "reached": r(_mean(reached(e, questions[e.question], entries) for e in rows)),
        "wrong_sense": r(_mean(wrong_sense(e, questions[e.question], entries) for e in rows)),
        "false_trigger": r(_mean(false_trigger(e, questions[e.question]) for e in rows)),
        "vocabulary_tokens": r(_mean(vocabulary_tokens(e) for e in rows)),
    }


def reached_delta(
    events: Sequence[Event],
    questions: Mapping[str, Question],
    entries: Mapping[str, Entry],
    *,
    a: str = "off",
    b: str = "on",
) -> dict[str, Any]:
    """The paired `b - a` delta of reached over the questions with a term, per question
    and repeat, with its clustered bootstrap interval (clusters: the question's first
    term, so questions about one term move together). Reported on its lower bound."""
    by = {(e.arm, e.repeat, e.key): e for e in events if not e.error}
    deltas: list[float] = []
    clusters: list[str] = []
    for (arm, repeat, key), e in sorted(by.items()):
        q = questions[e.question]
        other = by.get((b, repeat, key))
        if arm != a or other is None or not q.gold:
            continue
        ra, rb = reached(e, q, entries), reached(other, q, entries)
        if ra is None or rb is None:
            continue
        deltas.append(rb - ra)
        clusters.append(q.gold[0])
    boot = paired_bootstrap(deltas, clusters)
    return {
        "pair": f"{b} - {a}",
        "n": boot.n,
        "clusters": boot.clusters,
        "mean": round(boot.mean, 3),
        "lower_bound": round(boot.lb, 3),
        "upper_bound": round(boot.ub, 3),
    }


# --- gates -------------------------------------------------------------------------


def first_difference(a: str, b: str) -> int | None:
    """The offset of the first byte at which the UTF-8 of `a` and `b` differ; None when
    they are the same."""
    x, y = a.encode(), b.encode()
    for i, (p, q) in enumerate(zip(x, y, strict=False)):
        if p != q:
            return i
    return None if len(x) == len(y) else min(len(x), len(y))


_TAG = re.compile(r"<([a-z_]+)[ >]")


def rendered_section(rendered: str, offset: int) -> str:
    """The section of a pack's rendered text that holds byte `offset`: the last tag
    opened before it."""
    before = rendered.encode()[:offset].decode(errors="ignore")
    tags = _TAG.findall(before)
    return tags[-1] if tags else "(before the first section)"


def json_section(a: str, b: str) -> str:
    """Where two pack answers first differ: the top-level field, with the section of a
    differing block or the key of `section_meta`."""
    try:
        x, y = json.loads(a), json.loads(b)
    except ValueError:
        return "(not JSON)"
    if not isinstance(x, dict) or not isinstance(y, dict):
        return "(not an object)"
    for key in [*x, *(k for k in y if k not in x)]:
        if x.get(key) == y.get(key):
            continue
        u, v = x.get(key), y.get(key)
        if key == "blocks" and isinstance(u, list) and isinstance(v, list):
            for i, (p, q) in enumerate(zip(u, v, strict=False)):
                if p != q:
                    return f"blocks[{i}] ({p.get('section') if isinstance(p, dict) else '?'})"
            return f"blocks (lengths {len(u)} and {len(v)})"
        if isinstance(u, dict) and isinstance(v, dict):
            for k in [*u, *(k for k in v if k not in u)]:
                if u.get(k) != v.get(k):
                    return f"{key}.{k}"
        return str(key)
    return "(equal)"


def gate_pack(pairs: Sequence[PackPair]) -> Gate:
    receipts = []
    for p in pairs:
        if p.error:
            receipts.append(f"{p.label} vs {p.reference}: not compared, {p.error}")
            continue
        at = first_difference(p.off_rendered, p.ref_rendered)
        if at is not None:
            where = rendered_section(p.off_rendered, at)
            receipts.append(
                f"{p.label} vs {p.reference}: rendered differs at byte {at}, in {where}"
            )
            continue
        at = first_difference(p.off_json, p.ref_json)
        if at is not None:
            where = json_section(p.off_json, p.ref_json)
            receipts.append(f"{p.label} vs {p.reference}: JSON differs at byte {at}, in {where}")
    refs = sorted({p.reference for p in pairs})
    compared = sum(not p.error for p in pairs)
    detail = f"{compared} off packs compared with {', '.join(refs) or 'no reference'}"
    return Gate("zero overhead, pack", bool(pairs) and not receipts, detail, tuple(receipts))


def gate_plugin(events: Sequence[Event]) -> Gate:
    off = [e for e in events if e.arm == "off"]
    receipts = [
        f"{e.label}: {e.requests} request(s), {len(e.vocabulary) + len(e.file_vocabulary)} "
        f"character(s), body fields {list(e.body_fields)}"
        for e in off
        if e.requests or e.vocabulary or e.file_vocabulary or e.body_fields
    ]
    return Gate(
        "zero overhead, plugin",
        bool(off) and not receipts,
        f"{len(off)} off events",
        tuple(receipts),
    )


def gate_index(sessions: Sequence[Session]) -> Gate:
    told = [s for s in sessions if s.index]
    receipts = [
        f"{s.arm} repeat {s.repeat}: {shown_tokens(s.index)} tokens"
        for s in told
        if shown_tokens(s.index) > INDEX_TOKENS
    ]
    most = max((shown_tokens(s.index) for s in told), default=0)
    return Gate(
        "index budget",
        bool(told) and not receipts,
        f"at most {INDEX_TOKENS} tokens a session; largest {most} over {len(told)} sessions",
        tuple(receipts),
    )


def gate_prompt(events: Sequence[Event]) -> Gate:
    on = [e for e in events if e.arm == "on" and e.vocabulary]
    receipts = [
        f"{e.label}: {shown_tokens(e.vocabulary)} tokens"
        for e in on
        if shown_tokens(e.vocabulary) > PROMPT_TOKENS
    ]
    most = max((shown_tokens(e.vocabulary) for e in on), default=0)
    return Gate(
        "prompt budget",
        bool(on) and not receipts,
        f"at most {PROMPT_TOKENS} tokens a prompt; largest {most} over {len(on)} blocks",
        tuple(receipts),
    )


def gate_file(events: Sequence[Event], questions: Mapping[str, Question]) -> Gate:
    reads = [e for e in events if e.arm == "on" and e.file_vocabulary]
    receipts = []
    sizes = []
    for e in reads:
        lines = block_lines(e.file_vocabulary)
        where = f"{e.label} {questions[e.question].file}"
        if len(lines) > FILE_ENTRIES:
            receipts.append(f"{where}: {len(lines)} lines")
        for line in lines:
            sizes.append(shown_tokens(line))
            if shown_tokens(line) > LINE_TOKENS_MAX:
                receipts.append(f"{where}: {shown_tokens(line)} tokens in {line[:60]!r}")
    median = statistics.median(sizes) if sizes else 0
    if median > MEDIAN_LINE_TOKENS:
        receipts.append(f"median line {median} tokens over {len(sizes)} lines")
    return Gate(
        "file budget",
        bool(reads) and not receipts,
        f"at most {FILE_ENTRIES} lines a read, {LINE_TOKENS_MAX} tokens a line, median "
        f"{MEDIAN_LINE_TOKENS}; median {median} over {len(sizes)} lines",
        tuple(receipts),
    )


def gate_reached(
    events: Sequence[Event], questions: Mapping[str, Question], entries: Mapping[str, Entry]
) -> Gate:
    def share(arm: str) -> tuple[float | None, list[str], list[str]]:
        rows = [
            e
            for e in events
            if e.arm == arm and not e.error and questions[e.question].stratum == "ambiguous"
        ]
        scores = [(e, reached(e, questions[e.question], entries) or 0.0) for e in rows]
        missed = [e.label for e, r in scores if r < 1.0]
        got = [e.label for e, r in scores if r > 0.0]
        return _mean(r for _, r in scores), missed, got

    on, on_missed, _ = share("on")
    off, _, off_got = share("off")
    receipts = []
    if on is None or on < REACHED_ON:
        receipts += [f"on missed {label}" for label in on_missed] or ["no on event"]
    if off is None or off > REACHED_OFF:
        receipts += [f"off reached {label}" for label in off_got] or ["no off event"]

    def pct(v: float | None) -> str:
        return "n/a" if v is None else f"{v:.3f}"

    return Gate(
        "reached",
        not receipts,
        f"ambiguous: on {pct(on)} (at least {REACHED_ON}), off {pct(off)} (at most {REACHED_OFF})",
        tuple(receipts),
    )


def gate_oversized(events: Sequence[Event]) -> Gate:
    within = [e for e in events if e.arm == "on" and e.complete]
    receipts = [f"{e.label}: {e.requests} request(s)" for e in within if e.requests]
    return Gate(
        "oversized requests",
        not receipts,
        f"no namespace.try_ontology under the manifest caps; {len(within)} events",
        tuple(receipts),
    )


def gate_requests(events: Sequence[Event], failure_limit: float) -> Gate:
    """No arm with a larger share of failed events than `failure_limit`. The other gates
    read only the events that came back, so without this one a run whose requests mostly
    failed would pass on the rest. A failed session start marks each event of its
    session, so it counts here too."""
    receipts = []
    shares = {}
    for arm in ARMS:
        rows = [e for e in events if e.arm == arm]
        if not rows:
            continue
        failed = [e for e in rows if e.error]
        shares[arm] = f"{len(failed)}/{len(rows)}"
        # The share, as the paid arm's gate reads it: 0.29 * 100 is 28.999999999999996.
        if len(failed) / len(rows) > failure_limit:
            receipts.append(
                f"{arm}: {len(failed)} of {len(rows)} events failed, first "
                f"{failed[0].label}: {failed[0].error}"
            )
    return Gate(
        "request errors",
        bool(events) and not receipts,
        f"failed events per arm {shares}, at most {failure_limit:g} of an arm's events",
        tuple(receipts),
    )


def gate_cost(cost: HookCost | None) -> Gate:
    if cost is None:
        return Gate("hook cost", False, "not measured", ("the driver gave no figures",))
    receipts = [
        f"{what}: {ms:.2f} ms over {limit:g} ms"
        for what, ms, limit in (
            (f"match file parse ({cost.match_bytes} bytes)", cost.prompt_parse_ms, PROMPT_PARSE_MS),
            ("match of a 2,000-character prompt", cost.match_ms, MATCH_MS),
            (f"paths file parse and block ({cost.paths_bytes} bytes)", cost.file_ms, FILE_MS),
        )
        if ms > limit
    ]
    receipts += [
        f"{what} file: {size} bytes, under {COST_BYTES_SHARE:.0%} of its {cap}-byte cap"
        for what, size, cap in (
            ("match", cost.match_bytes, COST_MATCH_BYTES),
            ("paths", cost.paths_bytes, COST_PATHS_BYTES),
        )
        if size < COST_BYTES_SHARE * cap
    ]
    return Gate(
        "hook cost",
        not receipts,
        f"CPU a call: parse {cost.prompt_parse_ms:.2f} ms, match {cost.match_ms:.2f} ms, "
        f"file {cost.file_ms:.2f} ms",
        tuple(receipts),
    )


def drift_scores(steps: Sequence[DriftStep]) -> dict[str, dict[str, Any]]:
    """Per lane: precision (flagged steps that expected a flag, over flagged steps), recall
    per expected state but quiet, false positives (flagged steps that expected no flag),
    flagged steps whose ref did not list their `members_before`, flagged steps the
    worklist did not list, and each step not read with its error."""
    lanes: dict[str, list[DriftStep]] = defaultdict(list)
    for s in steps:
        lanes[s.lane].append(s)
    out = {}
    for lane, rows in sorted(lanes.items()):
        scored = [s for s in rows if not s.error]
        flagged = [s for s in scored if s.flagged]
        recall = {}
        for state in (*sorted(FLAGGED), UNRESOLVED):
            expected = [s for s in scored if s.expect == state]
            if expected:
                recall[state] = round(sum(s.hit for s in expected) / len(expected), 3)
        out[lane] = {
            "steps": len(rows),
            "errors": {s.case: s.error for s in rows if s.error},
            "precision": round(sum(s.hit for s in flagged) / len(flagged), 3) if flagged else None,
            "recall": recall,
            "false_positives": [s.case for s in flagged if not s.hit],
            "members_missing": {
                s.case: list(s.members_missing) for s in flagged if s.members_missing
            },
            "not_worklisted": [s.case for s in flagged if not s.worklisted],
            "missed": [
                f"{s.case} ({s.state})" for s in scored if s.expect != "quiet" and not s.hit
            ],
        }
    return out


def gate_drift(steps: Sequence[DriftStep]) -> Gate:
    """Precision in every lane, recall over every lane's removals, renames and renames to
    an unrelated name (unresolved, apart from the renames), no re-flag of a body edit
    after a confirm, and each flagged step's `members_before` listed and its entry on the
    worklist."""
    lanes = drift_scores(steps)
    receipts = []
    for lane, s in lanes.items():
        if s["precision"] is not None and s["precision"] < DRIFT_PRECISION:
            receipts.append(f"{lane}: precision {s['precision']}, flagged {s['false_positives']}")
        if s["errors"]:
            case, error = next(iter(s["errors"].items()))
            receipts.append(f"{lane}: {len(s['errors'])} step(s) not read, first {case}: {error}")
    scored = [s for s in steps if not s.error]
    for state in ("missing", "renamed", UNRESOLVED):
        expected = [s for s in scored if s.expect == state]
        got = sum(s.hit for s in expected)
        if expected and got / len(expected) < DRIFT_RECALL:
            receipts.append(
                f"{state}: recall {got}/{len(expected)}, missed "
                f"{[s.case for s in expected if not s.hit]}"
            )
    receipts += [
        f"{s.case}: flagged {s.state} after its confirm"
        for s in scored
        if s.after_confirm and s.expect == "quiet" and s.flagged
    ]
    receipts += [
        f"{s.case}: members_before missing {list(s.members_missing)}, listed {list(s.listed)}"
        for s in scored
        if s.flagged and s.members_missing
    ]
    receipts += [
        f"{s.case}: reads {s.state}, not on the worklist as a stale_term"
        for s in scored
        if s.flagged and not s.worklisted
    ]
    precisions = {lane: s["precision"] for lane, s in lanes.items()}
    return Gate(
        "drift",
        bool(steps) and not receipts,
        f"precision per lane {precisions}",
        tuple(receipts),
    )


def gates(
    *,
    events: Sequence[Event],
    sessions: Sequence[Session],
    pairs: Sequence[PackPair],
    cost: HookCost | None,
    questions: Mapping[str, Question],
    entries: Mapping[str, Entry],
    failure_limit: float,
    drift: Sequence[DriftStep] | None = None,
) -> list[Gate]:
    out = [
        gate_requests(events, failure_limit),
        gate_pack(pairs),
        gate_plugin(events),
        gate_index(sessions),
        gate_prompt(events),
        gate_file(events, questions),
        gate_reached(events, questions, entries),
        gate_oversized(events),
        gate_cost(cost),
    ]
    if drift is not None:
        out.append(gate_drift(drift))
    return out

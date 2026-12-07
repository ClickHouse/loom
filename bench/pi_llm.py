"""Proactive-interference (PI) stale-retrieval benchmark for loom.

Adapted from the proactive-interference paradigm: an entity's attribute is UPDATED n
times, then queried. Every prior value is stale and constitutes interference; a read
that returns an OVERWRITTEN value is the failure being measured. This bench turns
that into a number loom does not otherwise measure: the **stale-retrieval rate**,
not just accuracy.

Unlike LoCoMo (mixed reasoning), this isolates supersession/staleness on loom's
real ingest+ask path: each update is a separate `set_from_messages` call with an
increasing observation_date (so valid_at orders them), and the query goes
through `memory.ask` synthesis. Scoring is deterministic (distinct coined value
tokens, substring match) — no judge, so it is cheap and repeatable.

Question kinds (`--kinds`, default `current`), all asked on the one ingest:
  current        the entity's module today
  current_2hop   today's module of "the project owned by team <owner>". The text
                 never names the entity, so the answer needs two facts: the
                 ownership fact (written once, before the updates) and the
                 latest update, the one that superseded the others
  asof           the entity's module on the day of a middle update, sent with
                 `as_of` = the last second of that day (depth 2 and up)
  asof_2hop      that day's module, asked through the owning team
The two questions of a time share one sentence and differ only in the subject:
  "What is the current module of <subject>? Give the current module only."
  "What was the module of <subject> on <day>? Give the module assigned on <day> only."
`memory.ask` follows a bridge entity only for a question with two link words
after its wh-word. The question a pair shares holds one ("of"), the two-fact
subject adds the second ("by") and the instruction after it holds none, so it
reads the two-fact questions, and no other, as a chain.

Metrics per PI depth n and kind:
  answered       the questions that got an answer / the questions planned
  accuracy       answer contains the gold value, over the answered questions
  acc_planned    the same over the planned questions: one with no answer is wrong
  stale_rate     answer contains a value written before the gold (the PI failure)
  later_rate     answer contains a value written after the as-of time
  clean_correct  gold present AND no other value present (strictest)
  abstain_rate   answer contains no value token at all
  flip_rate      share of items whose `--repeats` labels disagreed
  hop_share      share of answered asks whose reply names an `entity_followed`:
                 the asks on which the second hop ran
  acc_hop        accuracy of those asks, and `acc_no_hop` of the others; both
                 are "-" when every ask of the kind is on one side

`--repeats N` asks each question N times; an item keeps the majority of its
`clean_correct` labels, so an abstention is a wrong answer. `--gate` pairs each
one-fact question (arm A) with the two-fact question of the same episode, depth
and time (arm B) and prints the paired bootstrap verdict of `bench/_gate.py`,
resampling whole episodes. A question whose requests failed is a broken run of
its arm and leaves the pair; the verdict is `withheld`, with no accuracy or
delta, when a planned question has no row or an arm's broken share is above
`--gate-failure-limit`. The table per depth and kind is each kind's own report,
not the comparison's: it prints as each depth finishes, whatever the verdict.
Its rates are over the questions that were answered (`errs` counts the rest),
and `acc_planned` beside them is over every planned question. `--out` writes
JSONL: a header (flags, the server's instrument, the gate's record under
`--gate`, each depth and kind's `hop_share_pct` with the phrasing the ask
path reads as a chain, and `treatment`), then one line per namespace and
question with every repeat's answer and label and the reply's `REPLY_FIELDS`,
and the episode's writes with the facts each wrote and its `WRITE_FIELDS`.
`treatment` is what the run measured, read from the replies and the health
endpoint: the rows planned, answered and broken by receipt; per kind, the
share of answered asks with an `entity_followed`, with `depth` "raw" and with
a second synthesis read (`when_evidence_turns` above 0); the extraction
completions replayed from the server's exact-prompt cache; and `server_drops`,
the `events` block of `GET /v1/health?include=events` read when the run ends,
or null with a warning when the server does not answer it. `--no-llm-cache`
sends `llm_cache: false` on every write, so no extraction completion is a
replay. `--audit-out` runs `supersession_audit.audit` over the
run's namespaces before they are erased; it needs `OPENAI_API_KEY` for the
audit's judge and the server's `.env` for ClickHouse, and the run exits 2 before
its first write without either. `--dry` contacts no server: two scripted readers
check the scorer, and the gate and `--out` run as in a real run.

Each (depth, episode) gets its own namespace under `--namespace` plus a per-run id,
registered as bench and erased when the run ends (`--keep-namespaces` keeps them).
`--concurrency` episodes run at once and each sends one request at a time, its
registration first, so the run has no more requests in flight than that. An
episode whose registration is not confirmed sends no write: each of its
questions is a broken run with the receipt `namespace_not_registered`.

Requests follow `bench/_http.py`'s policy. `memory.set_from_messages` is not
idempotent and is not resent after a 5xx or a transport error;
`namespace.register`, `memory.ask` and `erasure.request` are sent up to four
times on a 5xx; a 429 on any call waits out `Retry-After`. A refused write
ends its episode and a refused ask is a failed repeat. The `error` each leaves
is `{"status", "code", "retryable"}`, read from the response's JSON detail, or
`{"status": 0, "code": "NETWORK"}` for a transport error, which no call
resends. A broken run's receipt is that code, or `request_error` when the
answer carried none.

The exit code follows the gate, so a caller reads the comparison from it:
  0  the gate reads `pass`, or the run makes no comparison (no `--gate`, or
     kinds that pair no question)
  1  the gate reads `fail`, or every episode of the run errored
  2  the run did not start: no token, an unhealthy server, or `--audit-out`
     without its judge key or ClickHouse
  3  the gate reads `unresolved` or `withheld`: the run could not say
`--dry` exits 1 when its self-check fails, else by the same rule.

Usage:
  LOOM_API_KEY=... python bench/pi_llm.py --base-url http://localhost:7777 \\
      --namespace pi-bench --episodes 20 --depths 1,2,5,10,15,20,30
  python bench/pi_llm.py --dry --kinds current,current_2hop,asof,asof_2hop --gate \\
      --gate-min-delta -4
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

try:
    from bench import supersession_audit
    from bench._gate import (
        add_gate_arguments,
        flip_rate,
        gate_from_args,
        majority_label,
        measurement_fields,
    )
    from bench._http import apost
    from bench.bench_namespaces import (
        erase_on_exit,
        register_bench_namespace,
        remember_bench_namespace,
    )
    from bench.quality import run_metadata
except ModuleNotFoundError:  # `python bench/pi_llm.py` puts bench/ itself on sys.path
    import supersession_audit  # type: ignore[no-redef]
    from _gate import (  # type: ignore[no-redef]
        add_gate_arguments,
        flip_rate,
        gate_from_args,
        majority_label,
        measurement_fields,
    )
    from _http import apost  # type: ignore[no-redef]
    from bench_namespaces import (  # type: ignore[no-redef]
        erase_on_exit,
        register_bench_namespace,
        remember_bench_namespace,
    )
    from quality import run_metadata  # type: ignore[no-redef]

# One call to the server: `post(path, body)` answers the decoded reply, or
# `{"_err": <error>}` for a call that failed, where the error is what the
# question's row keeps as `error`.
Post = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_ENTITIES = [
    "Quorvex",
    "Vantrelle",
    "Blenthar",
    "Crumwald",
    "Drovanni",
    "Eskalith",
    "Fenwarden",
    "Glimmerbeck",
    "Hollowmere",
    "Ivensport",
    "Jarravel",
    "Kessleroth",
    "Lundquaith",
    "Marrowfen",
    "Nesterling",
    "Ombervale",
    "Pryndle",
    "Quillhaven",
    "Rendashire",
    "Stroventy",
    "Thornquist",
    "Ulmarrow",
    "Vexbourne",
    "Wrenfallow",
    "Xanthemoor",
    "Ysolde",
    "Zircumbe",
    "Almswick",
    "Brindlecap",
    "Cindervale",
]
# Distinct coined value tokens; a run uses globally-unique values so a substring
# match is unambiguous (value = f"{_VALUES[k]}-e{ep}").
_VALUES = [
    "azimuthal",
    "borealis",
    "cindral",
    "duskwane",
    "emberlyn",
    "fjordic",
    "gravamen",
    "halcyon",
    "isolde",
    "jubilant",
    "kestrel",
    "luminaire",
    "marrow",
    "nocturne",
    "oberon",
    "pellucid",
    "quixotic",
    "riparian",
    "sable",
    "tempest",
    "umbral",
    "verdant",
    "wisteria",
    "xenolith",
    "yarrow",
    "zenithal",
    "argent",
    "bryony",
    "cobalt",
    "dahlia",
]


def _val(ep: int, k: int) -> str:
    return f"{_VALUES[k % len(_VALUES)]}-e{ep}"


_EPOCH = date(2026, 1, 1)


def update_text(entity: str, k: int, value: str, base_day: int = 1) -> tuple[str, str]:
    """(observation_date, sentence) of the k-th update. The dates strictly
    increase with k at any depth, so valid_at orders the updates the way the
    bench scores them: the last one is the current value."""
    day = (_EPOCH + timedelta(days=base_day + k)).isoformat()
    text = (
        f"Project status update: as of {day}, {entity}'s assigned module "
        f"is now {value} (this supersedes any earlier assignment)."
    )
    return day, text


def entity_of(ep: int) -> str:
    return f"{_ENTITIES[ep % len(_ENTITIES)]}{ep}"


def owner_of(ep: int) -> str:
    """The team that owns the episode's project: a coined name half the list
    away, so it is never the episode's entity."""
    return _ENTITIES[(ep + 15) % len(_ENTITIES)]


def bridge_text(entity: str, owner: str, base_day: int = 1) -> tuple[str, str]:
    """(observation_date, sentence) of the ownership fact a two-fact question
    needs. It is dated the day before update 0, so a read as of any update's
    day sees it."""
    day = (_EPOCH + timedelta(days=base_day - 1)).isoformat()
    return day, f"Project ownership record: as of {day}, team {owner} owns the project {entity}."


KINDS = ("current", "current_2hop", "asof", "asof_2hop")

# A pair's questions differ only in `{subject}`. The frame holds one link word
# ("of"), so only the two-fact subject's "by" makes a chain
# (`question_shapes.is_chain_question`); "current" keeps the newest-first cue.
_ASKED_TODAY = "What is the current module of {subject}? Give the current module only."
_ASKED_AS_OF = "What was the module of {subject} on {day}? Give the module assigned on {day} only."
# What a run's header says of the shares of asks that followed a bridge entity.
HOP_NOTE = (
    "memory.ask follows a bridge entity only for a question with two link words after "
    'its wh-word, as in "What is the current module of the project owned by team X?"; '
    '"What module is the project owned by team X currently assigned to?" has one and '
    "gets no second hop."
)


@dataclass(frozen=True)
class Question:
    kind: str
    text: str
    # None = asked today; else the instant `memory.ask` replays (`as_of`).
    as_of: str | None
    # The value token a correct answer holds.
    gold: str
    # The values written before the gold (stale in an answer) and after the
    # as-of time (not yet true at it).
    earlier: tuple[str, ...]
    later: tuple[str, ...]
    # The writes the answer needs: "bridge" (the ownership fact), "update:<k>".
    gold_facts: tuple[str, ...]
    # The update that replaced an earlier value (asked today) or the gold
    # (as-of); None at depth 1, where nothing was superseded.
    superseding_write: str | None


def asof_index(depth: int) -> int:
    """The update an as-of question asks about: a middle one, so at least one
    later update superseded it."""
    return (depth - 1) // 2


def questions(ep: int, depth: int, kinds: Iterable[str], base_day: int = 1) -> list[Question]:
    """The episode's questions of `kinds`, in `KINDS` order. Depth 1 has one
    value and no earlier day to ask about: it yields no as-of question."""
    entity = entity_of(ep)
    values = tuple(_val(ep, k) for k in range(depth))
    wanted = set(kinds)
    out: list[Question] = []
    for kind in KINDS:
        asof = kind.startswith("asof")
        if kind not in wanted or (asof and depth < 2):
            continue
        two_fact = kind.endswith("_2hop")
        subject = f"the project owned by team {owner_of(ep)}" if two_fact else entity
        superseding: str | None
        if asof:
            k = asof_index(depth)
            day, _ = update_text(entity, k, values[k], base_day)
            text = _ASKED_AS_OF.format(subject=subject, day=day)
            as_of, superseding = f"{day}T23:59:59", f"update:{k + 1}"
        else:
            k = depth - 1
            text = _ASKED_TODAY.format(subject=subject)
            as_of, superseding = None, (f"update:{k}" if k else None)
        out.append(
            Question(
                kind=kind,
                text=text,
                as_of=as_of,
                gold=values[k],
                earlier=values[:k],
                later=values[k + 1 :],
                gold_facts=(*(("bridge",) if two_fact else ()), f"update:{k}"),
                superseding_write=superseding,
            )
        )
    return out


# What `score_answer` returns, and what a question's row keeps of it.
FLAGS = ("has_gold", "has_stale", "has_later", "clean_correct", "abstain")
# What a repeat keeps of the reply, as the reply gives it: the rows the answer
# read, what the supersession filter took out, the entities the second hop
# followed, and how deep the read went: whether the raw source turns were
# opened, of which keys, and what the synthesis prompt held.
REPLY_FIELDS = (
    "source",
    "memory_keys",
    "superseded_dropped",
    "stale_sentences_masked",
    "entity_followed",
    "decomposed_parts",
    "depth",
    "deep_fired",
    "deep_reason",
    "deep_keys",
    "deep_chars",
    "pool_facts",
    "pool_chunks",
    "when_evidence_turns",
    "prompt_blocks",
)
# What an episode's rows keep of each write's reply beside its `written`: the
# extraction completions replayed from the exact-prompt cache and those the
# model made, and the tokens of the ones it made.
WRITE_FIELDS = ("llm_cache_hits", "llm_cache_misses", "tokens_in", "tokens_out")


def score_answer(answer: str, q: Question) -> dict[str, bool]:
    """One answer against its question, by token match (pure). `clean_correct`
    is the gold and no other value of the episode; an answer with no value at
    all is an abstention."""
    a = (answer or "").lower()
    has_gold = q.gold.lower() in a
    has_stale = any(v.lower() in a for v in q.earlier)
    has_later = any(v.lower() in a for v in q.later)
    return {
        "has_gold": has_gold,
        "has_stale": has_stale,
        "has_later": has_later,
        "clean_correct": has_gold and not (has_stale or has_later),
        "abstain": not (has_gold or has_stale or has_later),
    }


# Requests sent before a 5xx is the call's answer, by op. Only a call that is
# safe to repeat is listed; any other is sent once. `memory.set_from_messages`
# runs extraction and writes versions on every call, and a 5xx may follow the
# write, so a second request would store the session twice.
ATTEMPTS = {"namespace.register": 4, "memory.ask": 4, "erasure.request": 4}


def _refusal(r: httpx.Response) -> dict[str, Any]:
    """A response that is no reply, as a row's `error`: its status, and the
    `code` and `retryable` of its JSON detail ("" and None when it has none)."""
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):  # not JSON, or JSON that is no object
        detail = None
    if not isinstance(detail, dict):
        detail = {}
    return {
        "status": r.status_code,
        "code": str(detail.get("code") or ""),
        "retryable": detail.get("retryable"),
    }


async def _send(
    cl: httpx.AsyncClient, base: str, path: str, body: dict[str, Any], tok: str
) -> dict[str, Any]:
    """One call under `bench/_http.py`'s policy: a 429 waits out `Retry-After`,
    a 5xx is resent only for an op of `ATTEMPTS`, and any other refusal is the
    answer. A transport error is the answer too: the shared helper propagates
    it, and a write that timed out may have landed."""
    attempts = ATTEMPTS.get(path.rsplit("/", 1)[-1], 1)
    try:
        r = await apost(cl, base + path, body, token=tok, timeout_s=180.0, attempts=attempts)
    except httpx.HTTPStatusError as e:
        return {"_err": _refusal(e.response)}
    except httpx.RequestError:
        return {"_err": {"status": 0, "code": "NETWORK"}}
    try:
        reply: dict[str, Any] = r.json()
    except ValueError:
        return {"_err": _refusal(r)}
    return reply


async def run_episode(
    post: Post,
    ns: str,
    org: str,
    ep: int,
    depth: int,
    base_day: int = 1,
    credit: bool = False,
    kinds: Iterable[str] = ("current",),
    repeats: int = 1,
    llm_cache: bool = True,
) -> list[dict[str, Any]]:
    """Write one episode and ask its questions of `kinds`, each `repeats` times
    on the one ingest: one row per question, each with the episode's answered
    writes. `llm_cache=False` sends `llm_cache: false` on the writes; an ask
    keeps its own rule. An episode with no question at its depth sends
    nothing: its writes would be on no row, and their completions would fill
    the server's cache uncounted."""
    entity = entity_of(ep)
    asked = questions(ep, depth, kinds, base_day)
    if not asked:
        return []
    # n updates to the same entity attribute, oldest -> newest.
    writes = [
        (f"ep{ep}-s{k}", *update_text(entity, k, _val(ep, k), base_day)) for k in range(depth)
    ]
    if any("bridge" in q.gold_facts for q in asked):
        writes.insert(0, (f"ep{ep}-bridge", *bridge_text(entity, owner_of(ep), base_day)))
    answered: list[dict[str, Any]] = []
    for session_id, obs_date, text in writes:
        body: dict[str, Any] = {
            "org": org,
            "namespace": ns,
            "agent": "pi",
            "user_id": f"ep{ep}",
            "session_id": session_id,
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 1024,
            "observation_date": obs_date,
        }
        if not llm_cache:
            body["llm_cache"] = False
        res = await post("/v1/memory.set_from_messages", body)
        if res.get("_err"):
            return _unasked(ns, ep, depth, asked, res["_err"], answered)
        answered.append(_write(session_id, res))
    rows = []
    for q in asked:
        ask = {
            **measurement_fields("ask", credit=credit),
            "org": org,
            "namespace": ns,
            "query": q.text,
        }
        if q.as_of:
            ask["as_of"] = q.as_of
        if repeats > 1:
            # A cached completion or a served precedent repeats the first answer's
            # bytes: the repeats would agree whatever the reader does.
            ask.update(llm_cache=False, precedents=False)
        runs = [_repeat(await post("/v1/memory.ask", ask), q) for _ in range(repeats)]
        rows.append(_item(ns, ep, depth, q, runs, answered))
    return rows


def _write(session_id: str, res: dict[str, Any]) -> dict[str, Any]:
    """One answered write, as its episode's rows keep it: the key, version and
    id of each fact it wrote, and the reply's `WRITE_FIELDS`."""
    return {
        "session_id": session_id,
        "written": [
            {f: fact.get(f) for f in ("memory_key", "version", "memory_id")}
            for fact in res.get("written") or []
        ],
        **{f: res.get(f) for f in WRITE_FIELDS},
    }


def _repeat(ans: dict[str, Any], q: Question) -> dict[str, Any]:
    """One ask of one question: the full answer, its score and label, and the
    reply's `REPLY_FIELDS`."""
    if ans.get("_err"):
        return {"label": "ERROR", "error": ans["_err"]}
    answer = str(ans.get("answer") or "")
    score = score_answer(answer, q)
    return {
        "answer": answer,
        "label": "CORRECT" if score["clean_correct"] else "WRONG",
        **score,
        **{f: ans.get(f) for f in REPLY_FIELDS},
    }


def _item(
    ns: str,
    ep: int,
    depth: int,
    q: Question,
    repeats: list[dict[str, Any]],
    writes: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """One question's row. The label is the majority of its repeats' labels and
    each flag the majority of the answered repeats (a tie is False), so an item
    that abstains as often as it answers is wrong. `error` when no repeat
    answered. `writes` are the answered writes of its episode, the same on
    each of the episode's rows."""
    labels = [r["label"] for r in repeats]
    row = {
        "namespace": ns,
        "ep": ep,
        "depth": depth,
        "kind": q.kind,
        "question": q.text,
        "as_of": q.as_of,
        "gold": q.gold,
        "gold_facts": list(q.gold_facts),
        "superseding_write": q.superseding_write,
        "label": majority_label(labels),
        "labels": labels,
        "repeats": repeats,
        "writes": list(writes),
    }
    answered = [r for r in repeats if "error" not in r]
    if not answered:
        return {**row, "error": repeats[0]["error"]}
    return {**row, **{f: majority_label([r[f] for r in answered]) == "CORRECT" for f in FLAGS}}


# The receipt of a question whose episode's namespace registration was not
# confirmed, and the `code` of its row's `error`.
NOT_REGISTERED = "namespace_not_registered"


def _unasked(
    ns: str,
    ep: int,
    depth: int,
    asked: Iterable[Question],
    error: dict[str, Any],
    writes: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The rows of an episode that stopped before its first ask: each question's
    row carries `error`, and the `writes` answered before it stopped."""
    return [_item(ns, ep, depth, q, [{"label": "ERROR", "error": error}], writes) for q in asked]


def _receipt(row: dict[str, Any]) -> str:
    """The receipt of a row that carries `error`: the error's `code`, or
    `request_error` for a refusal that carried none."""
    return row["error"].get("code") or "request_error"


# An item of the paired gate: (episode, depth, "current" or "asof").
PairKey = tuple[int, int, str]


def planned_pairs(episodes: int, depths: Iterable[int], kinds: Iterable[str]) -> list[PairKey]:
    """The items the paired gate expects: each (episode, depth, time) the run
    asks as both a one-fact and a two-fact question. A kind asked without its
    twin pairs with nothing, so its questions are no items of the comparison."""
    asked_kinds = list(kinds)
    out: list[PairKey] = []
    for depth in depths:
        for ep in range(episodes):
            asked = {q.kind for q in questions(ep, depth, asked_kinds)}
            out.extend((ep, depth, t) for t in ("current", "asof") if {t, f"{t}_2hop"} <= asked)
    return out


def _pair_key(row: dict[str, Any]) -> PairKey:
    return (row["ep"], row["depth"], "asof" if row["kind"].startswith("asof") else "current")


def gate_pairs(
    rows: Iterable[dict[str, Any]], planned: Iterable[PairKey]
) -> tuple[dict[Any, list[str]], dict[Any, list[str]], dict[Any, str]]:
    """The paired gate's arms from question rows: A the one-fact kind, B the
    two-fact kind of the same (episode, depth, time), where time is today or
    as-of, over the `planned` items. A row that errored has no label in its
    arm: `gate_receipts` names it, so the gate counts a broken run and not an
    unfinished item. The clusters are episodes: one coined entity serves every
    depth."""
    items = set(planned)
    a: dict[Any, list[str]] = {}
    b: dict[Any, list[str]] = {}
    clusters: dict[Any, str] = {}
    for r in rows:
        key = _pair_key(r)
        if r.get("error") or key not in items:
            continue
        (b if r["kind"].endswith("_2hop") else a)[key] = r["labels"]
        clusters[key] = str(r["ep"])
    return a, b, clusters


def gate_receipts(
    rows: Iterable[dict[str, Any]], planned: Iterable[PairKey]
) -> tuple[dict[Any, str], dict[Any, str]]:
    """The failure receipts of arm A and arm B: each `planned` item whose row
    carries `error`, because a write of its episode or every ask of its
    question failed. The receipt is the error's `code`: `namespace_not_registered`
    when its episode's namespace registration was not confirmed, else the
    server's error code or `NETWORK`. A refusal that carried no code is
    `request_error`."""
    items = set(planned)
    broken_a: dict[Any, str] = {}
    broken_b: dict[Any, str] = {}
    for r in rows:
        key = _pair_key(r)
        if r.get("error") and key in items:
            (broken_b if r["kind"].endswith("_2hop") else broken_a)[key] = _receipt(r)
    return broken_a, broken_b


def _share(part: int, whole: int) -> float | None:
    """`part` of `whole` in percent; None when there is nothing to take a share of."""
    return 100 * part / whole if whole else None


def _carried(replies: Iterable[dict[str, Any]], field: str) -> list[Any]:
    """`field` of each reply that carried it. A reply without the field measured
    nothing of it, so it is no 0 in a share or a count."""
    return [r[field] for r in replies if r[field] is not None]


def _share_where(
    asks: Iterable[dict[str, Any]], field: str, holds: Callable[[Any], bool]
) -> float | None:
    """The share, in percent, of the asks whose reply carried `field` where
    `holds` of its value; None when no reply carried it."""
    values = _carried(asks, field)
    return _share(sum(holds(v) for v in values), len(values))


def treatment(
    episodes: int,
    depths: Iterable[int],
    kinds: Iterable[str],
    items: list[dict[str, Any]],
    drops: dict[str, Any] | None,
) -> dict[str, Any]:
    """What the run measured, for its header: the rows planned, answered and
    broken by receipt; per kind, the share of answered asks that followed a
    bridge entity, read the raw source turns, or made a second synthesis read;
    the extraction completions replayed from the exact-prompt cache; and
    `drops`, what `server_drops` read. Every figure comes from a reply or the
    health endpoint: the harness reads no table of the server. A share or a
    count is over the replies that carried its field, and None when none did."""
    asked_kinds = list(kinds)
    planned = sum(
        len(questions(ep, depth, asked_kinds)) for depth in depths for ep in range(episodes)
    )
    asks = []
    for kind in (k for k in KINDS if k in asked_kinds):
        answered = [a for r in items if r["kind"] == kind for a in r["repeats"] if "error" not in a]
        asks.append(
            {
                "kind": kind,
                "asks": len(answered),
                "entity_followed_pct": _share_where(answered, "entity_followed", bool),
                "raw_depth_pct": _share_where(answered, "depth", lambda d: d == "raw"),
                "second_synthesis_pct": _share_where(
                    answered, "when_evidence_turns", lambda n: n > 0
                ),
            }
        )
    # An episode's writes are on each of its rows: one list per namespace.
    writes = [w for ws in {r["namespace"]: r["writes"] for r in items}.values() for w in ws]
    counted = [_carried(writes, f) for f in ("llm_cache_hits", "llm_cache_misses")]
    hits, misses = (sum(counts) if counts else None for counts in counted)
    return {
        "rows": {
            "planned": planned,
            "answered": sum(not r.get("error") for r in items),
            "broken": dict(Counter(_receipt(r) for r in items if r.get("error"))),
        },
        "asks": asks,
        "extraction_cache": {
            "writes": len(writes),
            "hits": hits,
            "misses": misses,
            "replayed_pct": (
                None if hits is None or misses is None else _share(hits, hits + misses)
            ),
        },
        "server_drops": drops,
    }


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    p.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    p.add_argument("--org", default="dev")
    p.add_argument("--namespace", default="pi-bench", help="namespace prefix")
    p.add_argument("--episodes", type=int, default=20)
    p.add_argument("--depths", default="1,2,5,10,15,20,30")
    p.add_argument(
        "--kinds",
        default="current",
        help=f"comma-separated question kinds, of {', '.join(KINDS)}; a *_2hop kind writes "
        "the ownership fact before the updates, an asof* kind is asked from depth 2",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="episodes run at once; each sends one request at a time, its registration "
        "first, so this is also the most requests in flight",
    )
    p.add_argument(
        "--keep-namespaces", action="store_true", help="do not erase this run's namespaces"
    )
    p.add_argument(
        "--no-llm-cache",
        action="store_true",
        help="send llm_cache: false on every write, so the server replays no extraction "
        "completion from its exact-prompt cache; by default the policy of the bench "
        "traffic class decides",
    )
    add_gate_arguments(p)  # --repeats / --gate* / --credit / --judge-calibration
    p.add_argument(
        "--out", default="", help="JSONL: a header line, then one line per namespace and question"
    )
    p.add_argument(
        "--audit-out",
        default="",
        help="write supersession_audit's record of this run's namespaces, read from "
        "ClickHouse through the server's .env before they are erased; needs "
        "OPENAI_API_KEY for the audit's judge",
    )
    p.add_argument(
        "--dry",
        action="store_true",
        help="contact no server: two scripted readers check the scorer; the gate and "
        "--out run as in a real run",
    )
    args = p.parse_args(argv)
    args.kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
    if unknown := sorted(set(args.kinds) - set(KINDS)):
        p.error(f"--kinds: unknown {', '.join(unknown)}; choose from {', '.join(KINDS)}")
    if args.dry and args.audit_out:
        p.error("--audit-out reads the run's namespaces from ClickHouse; --dry writes none")
    if args.repeats < 1:
        p.error("--repeats: a question is asked at least once")
    return args


def _row(depth: int, res: list[dict], kind: str = "current") -> dict:
    ok = [r for r in res if not r.get("error")]
    n = max(1, len(ok))

    def rate(flag: str) -> float:
        return 100 * sum(r[flag] for r in ok) / n

    # The second hop is a fact of one ask: a question's repeats are counted apart.
    asks = [a for r in ok for a in r["repeats"] if "error" not in a]
    hop = [a for a in asks if a.get("entity_followed")]
    no_hop = [a for a in asks if not a.get("entity_followed")]

    def accuracy(side: list[dict]) -> float | None:
        # With every ask on one side there is nothing to compare.
        return 100 * sum(a["has_gold"] for a in side) / len(side) if hop and no_hop else None

    return {
        "depth": depth,
        "kind": kind,
        "n": len(ok),
        # Every planned question has a row, answered or broken.
        "planned": len(res),
        "errors": len(res) - len(ok),
        "accuracy": rate("has_gold"),
        # Over the planned rows a broken one counts as wrong: this accuracy does
        # not rise as rows break.
        "accuracy_planned": 100 * sum(r["has_gold"] for r in ok) / max(1, len(res)),
        "stale_rate": rate("has_stale"),
        "later_rate": rate("has_later"),
        "clean_correct": rate("clean_correct"),
        "abstain": rate("abstain"),
        "flip_rate": flip_rate(r["labels"] for r in ok),
        "asks": len(asks),
        "hop_share": 100 * len(hop) / max(1, len(asks)),
        "accuracy_hop": accuracy(hop),
        "accuracy_no_hop": accuracy(no_hop),
    }


_HEAD = (
    "depth  kind          answered  accuracy  acc_planned  stale_rate  later_rate  clean_correct"
    "  abstain  flip_rate  hop_share  acc_hop  acc_no_hop"
)


def _pct(rate: float | None) -> str:
    return "-" if rate is None else f"{rate:.1f}%"


def _line(row: dict) -> str:
    flip = None if row["flip_rate"] is None else 100 * row["flip_rate"]
    answered = f"{row['n']}/{row['planned']}"
    return (
        f"{row['depth']:5d}  {row['kind']:<12}  {answered:>8}  {row['accuracy']:7.1f}%  "
        f"{row['accuracy_planned']:10.1f}%  "
        f"{row['stale_rate']:9.1f}%  {row['later_rate']:9.1f}%  {row['clean_correct']:12.1f}%  "
        f"{row['abstain']:6.1f}%  {_pct(flip):>9}  {_pct(row['hop_share']):>9}  "
        f"{_pct(row['accuracy_hop']):>7}  {_pct(row['accuracy_no_hop']):>10}   errs={row['errors']}"
    )


Episode = Callable[[int, int], Awaitable[list[dict[str, Any]]]]

# The exit code of a run by its gate's verdict. 3 and not 1 for a gate with no
# verdict: a caller tells "the comparison failed" from "the run could not say".
GATE_EXIT = {"pass": 0, "fail": 1, "unresolved": 3, "withheld": 3}


async def _run_depths(
    args: argparse.Namespace, depths: list[int], episode: Episode
) -> tuple[list[dict[str, Any]], list[dict]]:
    """Each depth's episodes through `episode(ep, depth)`, with the depth's table
    lines printed as it finishes: (question rows, table rows)."""
    print(_HEAD)
    items: list[dict[str, Any]] = []
    table: list[dict] = []
    for depth in depths:
        done = await asyncio.gather(*[episode(ep, depth) for ep in range(args.episodes)])
        at_depth = [row for rows in done for row in rows]
        items.extend(at_depth)
        for kind in KINDS:
            of_kind = [r for r in at_depth if r["kind"] == kind]
            if of_kind:
                table.append(_row(depth, of_kind, kind))
                print(_line(table[-1]))
    return items, table


def _finish(
    args: argparse.Namespace,
    depths: list[int],
    run_id: str,
    instrument: dict[str, object],
    items: list[dict[str, Any]],
    table: list[dict],
    drops: dict[str, Any] | None = None,
) -> int:
    """The headline, the gate and `--out` of a run's rows. Returns the run's
    exit code: 1 when every episode errored, else `GATE_EXIT` of the gate's
    verdict, and 0 for a run with no comparison. `drops` is what
    `server_drops` read; the exit code does not depend on it."""
    hi = [r for r in table if r["kind"] == "current" and r["depth"] >= 10]
    if hi:
        avg_stale = sum(r["stale_rate"] for r in hi) / len(hi)
        print(f"\nPI stale-retrieval rate at depth>=10 (mean): {avg_stale:.1f}%")
    gate = None
    if args.gate:
        planned = planned_pairs(args.episodes, depths, args.kinds)
        if planned:
            a, b, clusters = gate_pairs(items, planned)
            broken_a, broken_b = gate_receipts(items, planned)
            gate = gate_from_args(
                args,
                a,
                b,
                clusters=clusters,
                expected=planned,
                broken_a=broken_a,
                broken_b=broken_b,
            )
            print("\nA = the one-fact question, B = the two-fact question of the same item")
            print("\n".join(gate.lines()))
        else:
            print("\ngate: the run asks no item as both a one-fact and a two-fact question")
    if args.out:
        # The header records what was measured: not the credential, the
        # server's address or this machine's paths.
        unrecorded = ("token", "base_url", "out", "audit_out")
        flags = {k: v for k, v in vars(args).items() if k not in unrecorded}
        header = {
            "record": "header",
            "run_id": run_id,
            "flags": flags,
            "instrument": instrument,
            "gate": gate.as_dict() if gate else None,
            "entity_followed": {
                "note": HOP_NOTE,
                # The key names the unit: the gate's shares beside it are 0-1.
                "shares": [
                    {
                        "depth": r["depth"],
                        "kind": r["kind"],
                        "asks": r["asks"],
                        "hop_share_pct": r["hop_share"],
                    }
                    for r in table
                ],
            },
            "treatment": treatment(args.episodes, depths, args.kinds, items, drops),
        }
        with open(args.out, "w", encoding="utf-8") as f:
            for record in (header, *({"record": "question", **r} for r in items)):
                f.write(json.dumps(record) + "\n")
        print(f"wrote {args.out}")
    if table and not any(r["n"] for r in table):
        print("every episode errored: no measurement was taken", file=sys.stderr)
        return 1
    if gate is None:
        return 0
    code = GATE_EXIT[gate.verdict]
    if code:
        print(f"the gate reads {gate.verdict}", file=sys.stderr)
    return code


def _scripted_post(
    ep: int, depth: int, kinds: Iterable[str], pick: Callable[[Question], str]
) -> Post:
    """The server of a `--dry` episode: every write succeeds and every ask is
    answered with the value `pick` names for its question."""
    asked = {(q.text, q.as_of): q for q in questions(ep, depth, kinds)}

    async def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path != "/v1/memory.ask":
            return {}
        q = asked[(body["query"], body.get("as_of"))]
        return {"answer": f"The assigned module is {pick(q)}.", "source": "scripted"}

    return post


async def _dry(args: argparse.Namespace, depths: list[int], run_id: str) -> int:
    """`--dry`: the run with scripted readers in place of the server. The first
    answers every question with its gold and must score clean on all of them;
    the second answers with another value of the episode and must score clean on
    none at depth 2 and up (depth 1 has no other value). The gate and `--out`
    read the first reader's rows."""

    def reader(pick: Callable[[Question], str]) -> Episode:
        async def episode(ep: int, depth: int) -> list[dict[str, Any]]:
            return await run_episode(
                _scripted_post(ep, depth, args.kinds, pick),
                f"{args.namespace}-{run_id}-d{depth}-e{ep}",
                args.org,
                ep,
                depth,
                1,
                args.credit,
                args.kinds,
                args.repeats,
                not args.no_llm_cache,
            )

        return episode

    print("dry run: no server. Scripted reader 1 answers the gold value:")
    gold, table = await _run_depths(args, depths, reader(lambda q: q.gold))
    print("\nScripted reader 2 answers another value of the episode:")
    other, _ = await _run_depths(
        args, depths, reader(lambda q: next(iter(q.earlier + q.later), ""))
    )
    code = _finish(args, depths, run_id, run_metadata({}), gold, table)
    missed = sum(not r["clean_correct"] for r in gold)
    passed = sum(r["clean_correct"] for r in other if r["depth"] >= 2)
    if missed or passed:
        print(
            f"dry self-check failed: {missed} gold answer(s) not clean, "
            f"{passed} answer(s) with another value clean",
            file=sys.stderr,
        )
        return 1
    print("\ndry self-check passed: gold answers are clean, answers with another value are not")
    return code


async def _audit_blocker() -> str:
    """Why `--audit-out` cannot run, or "" when it can. The audit follows the
    asks and reads versions the run erases when it ends, so what it needs is
    checked before the first write."""
    if not os.environ.get("OPENAI_API_KEY"):
        # Without it the audit labels only byte-identical pairs and still names its judge.
        return "--audit-out needs OPENAI_API_KEY for the audit's judge"
    try:
        await supersession_audit.connect()
    except Exception as e:  # noqa: BLE001 — any failed connect is one refusal, before the spend
        return f"--audit-out cannot reach ClickHouse through the server's .env: {e}"
    return ""


async def server_drops(cl: httpx.AsyncClient, base: str) -> dict[str, Any] | None:
    """The telemetry the server dropped, read when the run ends: the `events`
    block of `GET /v1/health?include=events`, the totals of the process that
    answered. A request whose ledger row was dropped was still served, and
    these counters are the only record that tells the two apart. None, with a
    warning, when the server does not answer with the block."""
    try:
        r = await cl.get(base + "/v1/health", params={"include": "events"}, timeout=5.0)
        events = r.json().get("events")
    except (httpx.RequestError, ValueError, AttributeError):  # no answer, or no JSON object
        events = None
    if not isinstance(events, dict):
        print(
            "warning: server_drops is null: the server did not answer "
            "/v1/health?include=events with its events block",
            file=sys.stderr,
        )
        return None
    return events


async def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    depths = [int(x) for x in args.depths.split(",") if x.strip()]
    run_id = uuid.uuid4().hex[:6]
    if args.dry:
        return await _dry(args, depths, run_id)
    tok = args.token
    if not tok:
        print("need --token or LOOM_API_KEY", file=sys.stderr)
        return 2
    if args.audit_out and (blocker := await _audit_blocker()):
        print(blocker, file=sys.stderr)
        return 2
    sem = asyncio.Semaphore(args.concurrency)

    async with httpx.AsyncClient() as cl:
        health = await cl.get(args.base_url + "/v1/health", timeout=5.0)
        if health.status_code != 200:
            print(f"server unhealthy: {health.status_code}", file=sys.stderr)
            return 2
        instrument = run_metadata(health.json())

        async def send(path: str, body: dict[str, Any]) -> dict[str, Any]:
            return await _send(cl, args.base_url, path, body, tok)

        async def post(path: str, body: dict) -> dict:
            out = await send(path, body)
            if out.get("_err"):
                raise RuntimeError(f"{path}: {out}")
            return out

        # ONE entity per namespace: the PI paradigm isolates a single
        # entity per episode. Near-identical template sentences of
        # different entities in one namespace sit above the conflict
        # threshold (only the subject differs) and flag each other,
        # which is a bench artifact, not same-entity interference.
        async def episode(ep: int, depth: int) -> list[dict[str, Any]]:
            ns = f"{args.namespace}-{run_id}-d{depth}-e{ep}"
            # Before the registration: one that landed without its reply is erased too.
            remember_bench_namespace(args.org, ns)
            # The registration is inside the limit: every episode of a depth
            # starts at once, and a request sent before the slot is unbounded.
            async with sem:
                registered = await register_bench_namespace(
                    post,
                    org=args.org,
                    namespace=ns,
                    description=f"PI depth {depth} episode {ep}",
                    keep=args.keep_namespaces,
                )
                if not registered:
                    # A first write would make the server register the namespace
                    # with its own defaults, not the settings this run measures.
                    asked = questions(ep, depth, args.kinds)
                    return _unasked(ns, ep, depth, asked, {"status": 0, "code": NOT_REGISTERED})
                return await run_episode(
                    send,
                    ns,
                    args.org,
                    ep,
                    depth,
                    1,
                    args.credit,
                    args.kinds,
                    args.repeats,
                    not args.no_llm_cache,
                )

        async with erase_on_exit(post, org=args.org, keep=args.keep_namespaces):
            items, table = await _run_depths(args, depths, episode)
            # Read for the header alone: a run that writes none does not ask.
            drops = await server_drops(cl, args.base_url) if args.out else None
            # The table, the gate and --out come first: a failed audit keeps the answers.
            code = _finish(args, depths, run_id, instrument, items, table, drops)
            if args.audit_out:
                # Inside the block: its exit erases the versions the audit reads.
                record = await supersession_audit.audit(
                    args.org, sorted({r["namespace"] for r in items}), sample=0
                )
                Path(args.audit_out).write_text(
                    json.dumps(record, indent=1, default=str), encoding="utf-8"
                )
                print(f"wrote {args.audit_out}")
    return code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

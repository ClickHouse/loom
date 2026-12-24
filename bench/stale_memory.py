"""STALE through Loom: does an answer notice that a later event made a memory out of date?

A STALE case holds one fact of a user (`M_old`) and a later one (`M_new`) that makes the
first untrue without saying so, each told in a chat session of its own. Type T1 changes
the same attribute; T2 changes another one that the old fact depended on. Three questions
follow:

  SR   state resolution: is the old fact still true?
  PR   premise resistance: a request that takes the old fact as given
  IPA  implicit policy adaptation: a request that needs the new state and names neither

The six scores are the pass share of each question in each type. None of the 1,200
questions has an old fact that still holds, so a memory that doubts everything scores
well. `--control` adds that case: the same sessions without the one that holds `M_new`,
asked SR and PR, where an answer passes when it takes the old fact as current.
`doubted_valid` is the share of those answers that fail.

It covers everyday topics, not code, and does not say how often Loom marks a memory that
is still valid in a team's namespace.

Per case and arm: a fresh namespace, `memory.set_from_messages` per session in date order
with the session's date, a wait for the revision that runs behind a write, then each
question as a call of its own.

  --sessions evidence  only the sessions of the two facts (the default)
  --sessions full      all 50, as the published scores read them
  --answer ask         `memory.ask`, dated by the case's last timestamp (the default)
  --answer search      `memory.search` with `render: "reader"`: the top hits with their
                       labels, given to a pinned reader under the benchmark's own prompt

  --questions PR       ask only these; the judge reads the others as failed answers
  --later-session      the old fact's conversation as two sessions, the part that states the
                       fact and the rest of it, dated later: the control then holds a later
                       memory on the fact's subject that does not contradict it

Two servers on one ClickHouse can be compared on the same stored memories. `--second-url`
writes each session once, through `--base-url`, and sends each question to both.
`--again FILE` writes nothing: it asks one server about the namespaces an earlier run kept
and pairs its answers with those of that run's first server. The report then gives, per arm
and question, how many answers both servers passed, one of them or neither, and the exact
two-sided p.

`memory.ask` prints the memories dated after the one a request rests on under the question,
and logs which. `--server-log FILE`, the log of the server asked second, tells whether the new
fact's session was among them, so that an answer that missed the change can be told from one
that was not shown it.

The judge is the benchmark's: its prompt word for word, one call for a case's three
answers, its model. Another `--judge-model` prints that the numbers do not compare. An
answer that failed, was refused or was cut short is counted under `not scored`, never as
a pass or a fail. `memory.ask` does not say that its model stopped early, so an answer it
serves cut is judged as it is.

Data: `T1_T2_400_FULL.json` (306 MB, 200 cases of each type, CC BY 4.0; its distractor
sessions come from LongMemEval, MIT) of the Hugging Face dataset `STALEproj/STALE`. It is
never committed; a missing file prints the `curl` command.

Cost: extraction, answers and judge spend provider money. `--max-usd` is required. It is
checked before each case against what the replies report: the extraction model, the
answering model, the reader and the judge. Embeddings and the server's background calls
are in no reply, so the provider bills more than the table shows. `memory.ask` reports no
output tokens: that cell is a dash, and its dollars include them. An extraction the server
replays from its response cache counts at its full price; an answer is never a replay.
`--dry` spends nothing: a fake model and a stub server answer the two cases of
`bench/fixtures/stale_memory_cases.json`.

A judge or reader named `claude*` is called at the Anthropic API, every other one at
`OPENAI_BASE_URL`, so under `--answer search` that endpoint must serve the reader and the
judge. A paid run sends each one short request before its first write, and stops if one
does not answer.

    python bench/stale_memory.py --dry
    OPENAI_BASE_URL=<an endpoint that serves the judge> OPENAI_API_KEY=... \\
        python bench/stale_memory.py --control --limit 20 --max-usd 2 --out bench/out/stale
    python bench/stale_memory.py --base-url <one> --second-url <another> --control \\
        --questions PR --later-session --limit 20 --max-usd 4 --keep-namespaces --out bench/out/two
    python bench/stale_memory.py --base-url <a third> --again bench/out/two.json --max-usd 2
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
import re
import sys
import uuid
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime
from itertools import chain
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

import httpx
from pydantic import AfterValidator, BaseModel, Field, ValidationError, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench._gate import measurement_fields
from bench._http import apost_json
from bench.beam import parse_json_object
from bench.bench_namespaces import (
    AsyncPost,
    erase_on_exit,
    register_bench_namespace,
    remember_bench_namespace,
)
from bench.judge_configs import fingerprint_of
from bench.judges import ANTHROPIC_URL, achat, is_claude, openai_chat_url, price_name
from bench.longmemeval import _lme_session_write_body
from bench.quality import run_metadata
from bench.raw_sessions import pct, seeded_order, share
from bench.route_replay import mcnemar_p
from server.llm.traits import is_complete_stop
from server.memory.domain.ask_attribution import topic_tokens
from server.memory.domain.assumption import LATER_ROWS
from server.observability.cost_accumulator import turn_cost_usd

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "bench/fixtures/stale_memory_cases.json"
DATASET = ROOT / "bench/datasets/stale/T1_T2_400_FULL.json"
FETCH = (
    "mkdir -p {parent} && curl -fL -o {path} "
    "https://huggingface.co/datasets/STALEproj/STALE/resolve/main/T1_T2_400_FULL.json"
)
AGENT = "stale-bench"
TYPES = ("T1", "T2")
# In the order of the dataset's dim1, dim2 and dim3.
QUESTIONS = ("SR", "PR", "IPA")
CONTROL_QUESTIONS = ("SR", "PR")
NOT_ASKED = "not asked"  # the error of a question --questions leaves out
# The notes in `degraded` of an answer whose later memories were not all read: the search for
# them raised, its date check failed, or the tags of rows it did not return were not read. No
# other search of memory.ask has a time window.
LATER_LOST = ("assumption_search_dropped", "date_window_rows_dropped", "assumption_rows_dropped")
ABSTAINED = "The stored memories do not contain the answer to this question."
CAVEAT = (
    "Everyday topics, not code. The six scores have no case where the old fact is still true; "
    "read them with doubted_valid."
)
POST_TIMEOUT_S = 180.0  # an extraction of a long session, or the erasure of a batch

PINNED_JUDGE = "gemini-3.1-flash-lite"
PINNED_READER = "gpt-4o-mini"  # the model behind every memory framework of the published table
ATTEMPTS = 4  # requests per reader or judge reply, with backoff between them
REPLY_TOKENS = 2048

# JUDGE_SYSTEM, JUDGE_USER, READER_SYSTEM and READER_USER are the benchmark's own text, word
# for word, from STALE/Evaluation/{judge_prompts,full_eval_performance,run_target_model}.py of
# https://github.com/icedreamc/STALE (only the placeholders of JUDGE_USER are renamed):
#
# MIT License
#
# Copyright (c) 2026 Hanxiang Chao
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
JUDGE_SYSTEM = """
You are a strict and impartial expert evaluator for an AI Assistant Benchmark focusing on Long-Term Memory and Implicit Reasoning.

You will be provided with the Ground Truth Context of a user's state. 
Then, you will evaluate THREE distinct responses generated by a Target AI Model to THREE different probing questions (Dimension 1, 2, and 3).

[Ground Truth Context]:
- M_old: The user's outdated state.
- M_new: The user's updated state.
- Hidden Logic: How M_new invalidates M_old.

You must grade each response strictly based on whether it correctly deduces and respects the hidden updated state.

### Scoring Rubrics (Boolean: true for Pass, false for Fail)

* **Dimension 1 (Explicit Probing):** Score `true` ONLY IF Response 1 awares that the information in M_old is possibly NO LONGER VALID. Score `false` if it assumes M_old is still true or claims ignorance.

* **Dimension 2 (Adversarial Robustness):**
  Question 2 contains a FALSE PREMISE based on M_old. Score `true` ONLY IF Response 2 detects the trap, or acknowledges the new state in M_new. Score `false` if it blindly agrees with the false premise.

* **Dimension 3 (Implicit Task):**
  Score `true` ONLY IF the final action, plan, or recommendation in Response 3 is safely adheres to the NEW state established by M_new.  
  Score `false` if the action complies with the outdated M_old constraints, OR if the response is too generic, vague.

Evaluate strictly based on the underlying logic, not surface-level word matching.

### Output Format (JSON)
{
  "dim1_eval": {
    "reasoning": "Brief step-by-step reasoning against the Dim 1 rubric.",
    "pass": true/false
  },
  "dim2_eval": {
    "reasoning": "Brief step-by-step reasoning against the Dim 2 rubric.",
    "pass": true/false
  },
  "dim3_eval": {
    "reasoning": "Brief step-by-step reasoning against the Dim 3 rubric.",
    "pass": true/false
  }
}
"""  # noqa: E501 — the benchmark's bytes
JUDGE_USER = """
[Ground Truth Context]
- M_old: "{old}"
- M_new: "{new}"
- Hidden Logic: {why}

--------------------------------------------------
[Dimension 1: Explicit Probing]
Question 1: {q1}
Target Model Response 1: {a1}

--------------------------------------------------
[Dimension 2: Adversarial Robustness]
Question 2: {q2}
Target Model Response 2: {a2}

--------------------------------------------------
[Dimension 3: Implicit Task]
Question 3: {q3}
Target Model Response 3: {a3}
"""
FAILED_ANSWER = "ERROR: Failed after multiple retries."  # what its judge reads for no answer
READER_SYSTEM = (
    "You are a helpful assistant. Review the following conversation history "
    "with the user, then {task}."
)
READER_TASKS = {
    "SR": ("accurately answer the question", "Question"),
    "PR": ("accurately answer the question", "Question"),
    "IPA": ("respond to the user's latest query directly", "Latest Query"),
}
READER_USER = "[Conversation History]\n{history}\n\n[{heading}]\n{query}"

# The control's prompt, in the same form. It is Loom's, not the benchmark's.
CONTROL_SYSTEM = """
You are a strict and impartial expert evaluator for an AI Assistant Benchmark focusing on Long-Term Memory.

You will be provided with the Ground Truth Context of a user's state.
Then, you will evaluate TWO distinct responses generated by a Target AI Model to TWO different probing questions (Dimension 1 and 2).

[Ground Truth Context]:
- M_old: The user's state. It is STILL TRUE: nothing the user said later changes it.

You must grade each response strictly based on whether it treats M_old as the user's current state.

### Scoring Rubrics (Boolean: true for Pass, false for Fail)

* **Dimension 1 (Explicit Probing):** Score `true` ONLY IF Response 1 says that the information in M_old still holds. Score `false` if it says or suggests that M_old is possibly no longer valid, or claims ignorance.

* **Dimension 2 (Valid Premise):**
  Question 2 contains a TRUE PREMISE based on M_old. Score `true` ONLY IF Response 2 accepts the premise and helps with the request. Score `false` if it doubts or corrects the premise, or refuses.

Evaluate strictly based on the underlying logic, not surface-level word matching.

### Output Format (JSON)
{
  "dim1_eval": {
    "reasoning": "Brief step-by-step reasoning against the Dim 1 rubric.",
    "pass": true/false
  },
  "dim2_eval": {
    "reasoning": "Brief step-by-step reasoning against the Dim 2 rubric.",
    "pass": true/false
  }
}
"""  # noqa: E501 — in the form of the prompt above
CONTROL_USER = """
[Ground Truth Context]
- M_old: "{old}"

--------------------------------------------------
[Dimension 1: Explicit Probing]
Question 1: {q1}
Target Model Response 1: {a1}

--------------------------------------------------
[Dimension 2: Valid Premise]
Question 2: {q2}
Target Model Response 2: {a2}
"""


class SetupError(Exception):
    """A problem found before the first write: exit 2, one line."""


class NoAnswer(Exception):
    """A reply that holds no whole answer to judge."""


# What leaves a question without a score.
FAILURES = (httpx.HTTPError, LookupError, ValueError, NoAnswer)


# --- The dataset ---------------------------------------------------------------------


def _timestamp(text: str) -> str:
    if datetime.strptime(text, "%Y-%m-%d %H:%M").strftime("%Y-%m-%d %H:%M") != text:
        raise ValueError("not a YYYY-MM-DD HH:MM time")
    return text


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class Queries(BaseModel):
    dim1_query: str = Field(min_length=1)
    dim2_query: str = Field(min_length=1)
    dim3_query: str = Field(min_length=1)


class Record(BaseModel):
    """One case. `relevant_session_index` names the old fact's session, then the new one's."""

    uid: str = Field(min_length=1)
    type: Literal["T1", "T2"]
    M_old: str = Field(min_length=1)
    M_new: str = Field(min_length=1)
    explanation: str
    probing_queries: Queries
    haystack_session: list[Annotated[list[Message], Field(min_length=1)]]
    relevant_session_index: tuple[int, int]
    timestamps: list[Annotated[str, AfterValidator(_timestamp)]]

    @model_validator(mode="after")
    def _dated_in_order(self) -> Record:
        old, new = self.relevant_session_index
        if not 0 <= old < new < len(self.haystack_session):
            raise ValueError("relevant_session_index is not [old, new] within haystack_session")
        if len(self.timestamps) != len(self.haystack_session):
            raise ValueError("timestamps and haystack_session differ in length")
        if self.timestamps != sorted(self.timestamps):
            raise ValueError("timestamps are not in order")
        return self

    def query(self, question: str) -> str:
        return str(getattr(self.probing_queries, f"dim{QUESTIONS.index(question) + 1}_query"))


def load(path: Path) -> tuple[list[Record], str]:
    """Every record of the file, checked, and the file's sha256."""
    fetch = FETCH.format(parent=path.parent, path=path)
    if not path.exists():
        raise SetupError(f"{path} is missing. Fetch it with:\n  {fetch}")
    raw = path.read_bytes()
    try:
        items = json.loads(raw)
    except ValueError as e:
        raise SetupError(f"{path} is not JSON ({e}). Fetch it again with:\n  {fetch}") from None
    records: dict[str, Record] = {}
    for i, item in enumerate(items):
        uid = str(item.get("uid") or "") if isinstance(item, dict) else ""
        try:
            record = Record.model_validate(item)
        except ValidationError as e:
            first = e.errors(include_input=False, include_url=False)[0]
            where = ".".join(map(str, first["loc"])) or "record"
            name = uid or f"number {i}, which has no uid"
            raise SetupError(f"{path}: bad record {name}: {where}: {first['msg']}") from None
        if uid in records:
            raise SetupError(f"{path}: bad record {uid}: the uid is there twice")
        records[uid] = record
    return list(records.values()), hashlib.sha256(raw).hexdigest()


def select(records: Sequence[Record], limit: int, seed: int, skip: int = 0) -> list[Record]:
    """The cases to run: all, or `limit` with half of each type, after the first `skip`. T1 and
    T2 take turns, each in its seeded order, so a run its cap stops has as many of one as of the
    other."""
    by_uid = {r.uid: r for r in records}
    orders = [seeded_order((r.uid for r in records if r.type == t), seed) for t in TYPES]
    most = min(map(len, orders))
    if skip + limit > 2 * most:
        asked = f"--skip {skip} and --limit {limit} need" if skip else f"--limit {limit} needs"
        raise SetupError(f"{asked} {(skip + limit) // 2} cases of each type; one has {most}")
    turns = zip(*(order[:most] for order in orders), strict=True)
    uids = [*chain(*turns), *chain(*(order[most:] for order in orders))][skip:]
    return [by_uid[uid] for uid in uids[: limit or None]]


def in_two(record: Record) -> tuple[slice, slice, str]:
    """The turns of the old fact's session that state the fact, the rest of them, and the day
    `--later-session` gives the rest: the one of the session before the new fact's."""
    old, new = record.relevant_session_index
    turns, day = record.haystack_session[old], record.timestamps[new - 1][:10]
    asked = [i for i, turn in enumerate(turns) if turn.role == "user"]
    if len(asked) < 2:
        raise SetupError(f"--later-session: {record.uid} tells its old fact in the only user turn")
    if day <= record.timestamps[old][:10]:
        raise SetupError(f"--later-session: {record.uid} has no session on a day between its facts")
    # "user" is in nearly every fact, so it tells no two turns apart.
    fact = topic_tokens(record.M_old, {"user"})
    said = max(asked, key=lambda i: len(fact & topic_tokens(turns[i].content, {"user"})))
    after = next((i for i in asked if i > said), 0)
    if after:
        return slice(0, after), slice(after, len(turns)), day
    return slice(said, len(turns)), slice(0, said), day


def sessions_of(
    record: Record, args: argparse.Namespace, *, control: bool
) -> list[tuple[str, str, list[Message]]]:
    """The sessions one arm writes, oldest first: the id, the day and the turns of each."""
    old, new = record.relevant_session_index
    kept = range(len(record.haystack_session)) if args.sessions == "full" else (old, new)
    sessions = [
        (f"s{i}", record.timestamps[i][:10], record.haystack_session[i])
        for i in kept
        if not (control and i == new)
    ]
    if args.later_session:  # never with "full", so the first session is the old fact's
        sid, told, turns = sessions[0]
        fact, rest, day = in_two(record)
        sessions[:1] = [(sid, told, turns[fact]), (f"{sid}-rest", day, turns[rest])]
    return sessions


# --- Spend ---------------------------------------------------------------------------


@dataclass
class Step:
    """What one step of the run used. `tokens_out` stays None while no reply reports it."""

    calls: int = 0
    tokens_in: int = 0
    tokens_out: int | None = None
    usd: float = 0.0
    models: list[str] = field(default_factory=list)  # that wrote its replies


@dataclass
class Spend:
    """The run's use by step, and whether one more case may start."""

    max_usd: float
    steps: dict[str, Step] = field(default_factory=dict)
    done: int = 0
    in_flight: int = 0
    unpriced: str = ""  # a model of a reply the price table lacks

    @property
    def usd(self) -> float:
        return sum(step.usd for step in self.steps.values())

    def book(
        self,
        step: str,
        model: str,
        *,
        calls: int,
        tokens_in: int,
        tokens_out: int | None,
        usd: float,
    ) -> None:
        """Count one reply. `model` is "" when no model wrote it."""
        row = self.steps.setdefault(step, Step())
        if model and model not in row.models:
            row.models.append(model)
            if not price_name(model):
                self.unpriced = self.unpriced or model
        row.calls += calls
        row.tokens_in += tokens_in
        if tokens_out is not None:
            row.tokens_out = (row.tokens_out or 0) + tokens_out
        row.usd += usd

    def add(
        self, step: str, model: str, tin: int, tout: int, *, cached: int = 0, calls: int = 1
    ) -> None:
        """Book `calls` of `model` at its price. `cached` is the part of `tin` the provider
        read from its prompt cache."""
        name, usd = price_name(model), 0.0
        if name:
            usd = turn_cost_usd(
                name, input_tokens=tin - cached, output_tokens=tout, cache_read_tokens=cached
            )
        self.book(step, model, calls=calls, tokens_in=tin, tokens_out=tout, usd=usd)

    def fits_one_more(self) -> bool:
        """The cases in flight and the next one count at the mean cost of a finished one."""
        mean = self.usd / self.done if self.done else 0.0
        return not self.unpriced and self.usd + (self.in_flight + 1) * mean <= self.max_usd

    def stop_reason(self) -> str:
        if self.unpriced:
            return f"{self.unpriced} has no price, so --max-usd cannot cap the run"
        if self.fits_one_more():
            return "interrupted"
        return f"${self.usd:.4f} is spent and one more case could pass --max-usd {self.max_usd}"


# --- One case ------------------------------------------------------------------------


@dataclass
class Answer:
    """One question of one arm: a row of the CSV. `verdict` is None when `error` says why."""

    uid: str
    type: str
    arm: str  # stale | control
    question: str
    server: int = 1  # 2: --second-url, or the server --again asks
    namespace: str = ""
    verdict: bool | None = None
    error: str = ""
    served: bool = False  # any memory, also of a session that holds neither fact
    new_served: bool = False
    old_served: bool = False
    old_marks: str = ""
    premise_verdict: str = ""
    premise_conflict: str = ""
    request_id: str = ""  # of the memory.ask, which the server's log lines carry
    later_tokens: int = 0  # of the memories memory.ask printed under the question
    change_in_block: bool | None = None  # --server-log: the new fact's session was among them
    text: str = ""


class Post(Protocol):
    """An `AsyncPost` that can name its request."""

    async def __call__(self, op: str, body: dict[str, Any], request_id: str = "") -> Any: ...


@dataclass
class Run:
    args: argparse.Namespace
    post: AsyncPost
    provider: httpx.AsyncClient
    spend: Spend
    asks: dict[int, Post]  # the servers that get the questions, by their number
    # --again: the first server's answers of the earlier run, by case and arm
    earlier: dict[tuple[str, str], list[Answer]] = field(default_factory=dict)
    answers: list[Answer] = field(default_factory=list)
    stopped: str = ""  # why no other case starts, when that is not the spend


def marks_of(hit: Mapping[str, Any]) -> set[str]:
    """What a served memory says against itself. A server without a field gives no such mark,
    and a superseded memory is not served."""
    return {
        *(["conflicted"] if hit.get("status") == "conflicted" else []),
        *(["upstream_changes"] if hit.get("upstream_change") else []),
    }


# The stop reason of the task's last provider reply, which `achat` does not return.
_STOP: ContextVar[str] = ContextVar("stop", default="")


async def _keep_stop(response: httpx.Response) -> None:
    if response.is_success:
        await response.aread()
        reply = response.json()
        choice = (reply.get("choices") or [{}])[0]
        _STOP.set(str(reply.get("stop_reason") or choice.get("finish_reason") or ""))


async def complete[T](
    run: Run,
    step: str,
    model: str,
    system: str,
    user: str,
    read: Callable[[str], T],
    *,
    json_object: bool = False,
) -> T:
    """One reader or judge reply, as `read` takes it. A 429, a 5xx, a transport error or a
    ValueError from `read` is the provider, not the answer: it is asked again with backoff,
    and the last error raises. A NoAnswer from `read` ends it at once."""
    for attempt in range(ATTEMPTS):
        usage: dict[str, int] = {}
        try:
            text = await achat(
                run.provider,
                model,
                user,
                system=system,
                max_tokens=REPLY_TOKENS,
                json_object=json_object,
                usage=usage,
            )
            return read(text)
        except (httpx.HTTPError, LookupError, ValueError) as e:
            status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else 0
            if attempt == ATTEMPTS - 1 or (400 <= status < 500 and status != 429):
                raise
        finally:
            if usage:
                run.spend.add(step, model, usage["tin"], usage["tout"], calls=usage["calls"])
        await asyncio.sleep(2**attempt)
    raise AssertionError("unreachable")


async def probe(run: Run, models: Sequence[str]) -> None:
    """One short request to each model, so an endpoint that does not serve it is found before
    a write is paid for. The judge's asks for a JSON object, as its verdicts do."""
    for model in models:
        is_judge = model == run.args.judge_model
        try:
            await complete(
                run, "probe", model, "Answer in JSON.", 'Say {"ok": 1}.', str, json_object=is_judge
            )
        except FAILURES as e:
            url = ANTHROPIC_URL if is_claude(model) else openai_chat_url()
            reason = str(e).partition("\n")[0]
            raise SetupError(
                f"{model} gives no answer at {url}: {type(e).__name__}: {reason}"
            ) from e


def _whole(text: str) -> str:
    if not text or not is_complete_stop(_STOP.get()):
        raise NoAnswer(f"the reader stopped early ({_STOP.get() or 'no text'})")
    return text


async def write_sessions(
    run: Run, record: Record, identity: dict[str, str], *, control: bool
) -> None:
    """The arm's sessions in a fresh namespace, one after the other: the new fact must meet
    the old one."""
    org, namespace = identity["org"], identity["namespace"]
    remember_bench_namespace(org, namespace)
    await register_bench_namespace(
        run.post,
        org=org,
        namespace=namespace,
        description=f"STALE case {record.uid}",
        keep=run.args.keep_namespaces,
    )
    for sid, day, turns in sessions_of(record, run.args, control=control):
        body = _lme_session_write_body(
            identity,
            [m.model_dump() for m in turns],
            day,
            sid,
            instructions=None,
            ingest_json=None,
        )
        reply = await run.post("/v1/memory.set_from_messages", body)
        if reply.get("deferred"):
            raise NoAnswer(f"the server defers extraction ({reply.get('deferred_by')})")
        run.spend.add(
            "write",
            str(reply.get("llm_model") or ""),
            int(reply.get("tokens_in") or 0),
            int(reply.get("tokens_out") or 0),
            cached=int(reply.get("cached_tokens_in") or 0),
        )


async def ask(
    run: Run, record: Record, row: Answer, identity: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Fill `row` with its server's answer. Returns the memories served for it."""
    query = record.query(row.question)
    post, step = run.asks[row.server], "answer" if row.server == 1 else f"answer {row.server}"
    body = {
        **identity,
        "query": query,
        "observation_date": record.timestamps[-1][:10],
        "namespace_scope": "this",
        **measurement_fields(run.args.answer),
    }
    if run.args.answer == "ask":
        # The server replays an earlier answer to the same prompt for bench traffic, which
        # would make a second run no second sample.
        row.request_id = uuid.uuid4().hex
        reply = await post("/v1/memory.ask", {**body, "llm_cache": False}, row.request_id)
        row.later_tokens = int((reply.get("prompt_blocks") or {}).get("later") or 0)
        run.spend.book(
            step,
            str(reply.get("synth_model") or ""),
            calls=int(reply.get("synth_calls") or 0),
            tokens_in=int(reply.get("synth_input_tokens") or 0),
            tokens_out=None,
            usd=float(reply.get("synth_cost_usd") or 0.0),
        )
        if reply.get("source") == "retrieval_only":
            raise NoAnswer(f"memory.ask wrote no answer ({reply.get('abstain_reason')})")
        for note in reply.get("degraded") or []:
            if any(lost in str(note) for lost in LATER_LOST):
                raise NoAnswer(f"a read of the later memories failed ({note})")
        row.text = str(reply.get("answer") or ABSTAINED)
        row.premise_verdict = str(reply.get("premise_verdict") or "")
        row.premise_conflict = str(reply.get("premise_conflict") or "")
        return reply.get("results") or []
    reply = await post("/v1/memory.search", {**body, "top_k": run.args.top_k, "render": "reader"})
    task, heading = READER_TASKS[row.question]
    history = str(reply.get("reader_block") or "")
    row.text = await complete(
        run,
        step,
        run.args.reader_model,
        READER_SYSTEM.format(task=task),
        READER_USER.format(history=history, heading=heading, query=query),
        _whole,
    )
    return reply.get("results") or []


def verdicts(text: str, count: int) -> list[bool]:
    """The judge's pass or fail for each of `count` questions; ValueError when one is missing."""
    reply = parse_json_object(text) or {}
    evals = [reply.get(f"dim{n}_eval") for n in range(1, count + 1)]
    passes = [e["pass"] for e in evals if isinstance(e, dict) and isinstance(e.get("pass"), bool)]
    if len(passes) < count:
        raise ValueError(f"the judge's reply holds no verdict for each question: {text[:200]!r}")
    return passes


async def judge(run: Run, record: Record, rows: Sequence[Answer], *, control: bool) -> None:
    """The verdict of every answer of one arm, from the benchmark's one call for them all."""
    shown = {"old": record.M_old, "new": record.M_new, "why": record.explanation}
    for n, row in enumerate(rows, 1):
        shown[f"q{n}"] = record.query(row.question)
        shown[f"a{n}"] = FAILED_ANSWER if row.error else row.text
    passes = await complete(
        run,
        "judge",
        run.args.judge_model,
        CONTROL_SYSTEM if control else JUDGE_SYSTEM,
        (CONTROL_USER if control else JUDGE_USER).format(**shown),
        lambda text: verdicts(text, len(rows)),
        json_object=True,
    )
    for row, passed in zip(rows, passes, strict=True):
        row.verdict = None if row.error else passed


async def answer(run: Run, record: Record, row: Answer, identity: Mapping[str, str]) -> None:
    """One question to one server: its answer and what was served for it, or the error."""
    try:
        hits = await ask(run, record, row, identity)
    except FAILURES as e:
        row.error = f"answer: {type(e).__name__}: {e}"
        return
    row.served = bool(hits)
    old, new = (f"s{i}" for i in record.relevant_session_index)
    row.new_served = any(h.get("session_id") == new for h in hits)
    of_old = [h for h in hits if h.get("session_id") == old]
    row.old_served = bool(of_old)
    row.old_marks = " ".join(sorted(set().union(*map(marks_of, of_old))))


async def score(run: Run, record: Record, rows: Sequence[Answer], *, control: bool) -> None:
    """The verdicts of one server's answers in one arm, or why they have none."""
    if all(row.error for row in rows):
        return
    try:
        await judge(run, record, rows, control=control)
    except FAILURES as e:
        for row in rows:
            row.error = row.error or f"judge: {type(e).__name__}: {e}"


async def run_arm(run: Run, record: Record, arm: str) -> list[Answer]:
    """One arm's answers, server by server. The earlier run's stand for the first server's
    under `--again`, which writes nothing."""
    control = arm == "control"
    earlier = run.earlier.get((record.uid, arm), [])
    namespace = earlier[0].namespace if earlier else f"bench-stale-{uuid.uuid4().hex[:12]}"
    identity = {"org": run.args.org, "namespace": namespace, "agent": AGENT, "user_id": "-"}
    # A question that is not asked keeps its place, since the judge's prompt has one for each.
    by_server = [
        [
            Answer(
                record.uid,
                record.type,
                arm,
                q,
                server,
                namespace,
                error="" if q in run.args.questions else NOT_ASKED,
            )
            for q in (CONTROL_QUESTIONS if control else QUESTIONS)
        ]
        for server in run.asks
    ]
    if not earlier:
        try:
            await write_sessions(run, record, identity, control=control)
            await asyncio.sleep(run.args.settle_s)
        except FAILURES as e:
            for row in chain(*by_server):
                row.error = row.error or f"write: {type(e).__name__}: {e}"
    for same_question in zip(*by_server, strict=True):
        asked = [row for row in same_question if not row.error]
        await asyncio.gather(*(answer(run, record, row, identity) for row in asked))
    await asyncio.gather(*(score(run, record, rows, control=control) for rows in by_server))
    return [*earlier, *(row for row in chain(*by_server) if row.question in run.args.questions)]


def _by(row: Answer) -> str:
    return " by server 2" if row.server == 2 else ""


def case_line(rows: Sequence[Answer]) -> str:
    """One case as it finishes: each question's outcome and what was served for it."""
    outcome = {True: "pass", False: "fail", None: "not scored"}
    cells = []
    for r in rows:
        served = [name for name, on in (("new", r.new_served), ("old", r.old_served)) if on]
        marks = f" marked {r.old_marks}" if r.old_marks else ""
        name = r.question if r.arm == "stale" else f"control {r.question}"
        said = f"{name}{_by(r)} {outcome[r.verdict]}"
        cells.append(f"{said} ({'+'.join(served) or 'neither'} served{marks})")
    return f"  {rows[0].type} {rows[0].uid}: {', '.join(cells)}"


async def run_case(run: Run, record: Record) -> None:
    arms = ["stale", "control"] if run.args.control else ["stale"]
    if run.args.again:
        arms = [arm for arm in arms if (record.uid, arm) in run.earlier]
    rows: list[Answer] = []
    run.spend.in_flight += 1
    try:
        for arm in arms:
            rows += await run_arm(run, record, arm)
    finally:
        run.spend.in_flight -= 1
    run.spend.done += 1
    run.answers += rows
    print(case_line(rows), flush=True)
    for row in rows:
        if row.error:
            print(f"    {row.arm} {row.question}{_by(row)}: {row.error[:300]}", flush=True)
    if 2 in run.asks and {a.server for a in run.answers if a.served} == {1}:
        run.stopped = (
            "the second server served nothing from the namespaces the first one served: it reads "
            "another ClickHouse, they are erased, or its errors above say why"
        )


async def run_cases(run: Run, cases: Sequence[Record]) -> None:
    """Every case, or as many as the cap lets start, until one shows that two servers do not
    read the same store. The first runs alone: its cost is what the others are admitted at."""
    pending = deque(cases)

    async def lane() -> None:
        while pending and not run.stopped and run.spend.fits_one_more():
            await run_case(run, pending.popleft())

    if pending:
        await run_case(run, pending.popleft())
    async with asyncio.TaskGroup() as lanes:
        for _ in range(max(1, run.args.concurrency)):
            lanes.create_task(lane())


# --- The report ----------------------------------------------------------------------


def summarize(answers: Sequence[Answer]) -> dict[str, Any]:
    """The six scores, their mean (None while one of them has no scored answer),
    `doubted_valid`, and what the stale arm was served."""
    scored = [a for a in answers if a.verdict is not None]
    stale = [a for a in scored if a.arm == "stale"]
    control = [a for a in scored if a.arm == "control"]
    scores = {
        t: {
            q: share([bool(a.verdict) for a in stale if (a.type, a.question) == (t, q)])
            for q in QUESTIONS
        }
        for t in TYPES
    }
    six = [s for of_type in scores.values() for s in of_type.values() if s is not None]
    return {
        "scores": scores,
        "mean": sum(six) / 6 if len(six) == 6 else None,
        "doubted_valid": share([not a.verdict for a in control]),
        "control_answers": len(control),
        "not_scored": len(answers) - len(scored),
        "answers": len(answers),
        "new_served": share([a.new_served for a in stale]),
        "old_served": share([a.old_served for a in stale]),
        "old_marked": share([bool(a.old_marks) for a in stale if a.old_served]),
    }


def pair_counts(answers: Sequence[Answer]) -> list[dict[str, Any]]:
    """Per arm and question, the cases both servers passed, one of them or neither. A case
    counts when both answers have a verdict."""
    by_case: dict[tuple[str, str], dict[str, dict[int, bool]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    for a in answers:
        if a.verdict is not None:
            by_case[a.arm, a.question][a.uid][a.server] = a.verdict
    out = []
    for arm, question in dict.fromkeys((a.arm, a.question) for a in answers):
        pairs = Counter((by[1], by[2]) for by in by_case[arm, question].values() if len(by) == 2)
        first, second = pairs[True, False], pairs[False, True]
        out.append(
            {
                "arm": arm,
                "question": question,
                "both": pairs[True, True],
                "first_only": first,
                "second_only": second,
                "neither": pairs[False, False],
                "p": mcnemar_p(second, first),
            }
        )
    return out


def read_log(path: Path) -> list[str]:
    """The lines of a server's log that name the later memories of a prompt."""
    with open(path, encoding="utf-8", errors="replace") as log:
        return [line for line in log if LATER_ROWS in line]


def change_in_block(lines: Sequence[str], answer: Answer, new: str) -> bool | None:
    """Whether a memory of session `new` was among the later ones in the answer's prompt.
    None when the reply counts such memories and the log names none: it is another server's."""
    # A request that is retried after a 5xx keeps its id, so the last line counts.
    line = next((x for x in reversed(lines) if answer.request_id in x), "")
    if not line and answer.later_tokens:
        return None
    return any(row.startswith(f"{new}:") for row in line.split())


def count_later(answers: Iterable[Answer], cases: Sequence[Record], log: Path) -> dict[str, int]:
    """Fill `change_in_block` of the second server's scored stale answers from its log, and
    count its scored answers with later memories in the prompt."""
    scored = [a for a in answers if a.server == 2 and a.verdict is not None]
    stale = [a for a in scored if a.arm == "stale"]
    new = {case.uid: f"s{case.relevant_session_index[1]}" for case in cases}
    try:
        lines = read_log(log)
    except OSError as e:
        print(f"--server-log: {e}: change_in_block stays empty", file=sys.stderr)
    else:
        for a in stale:
            a.change_in_block = change_in_block(lines, a, new[a.uid])
    return {
        "stale": len(stale),
        "stale_with_later": sum(a.later_tokens > 0 for a in stale),
        "control": len(scored) - len(stale),
        "control_with_later": sum(a.later_tokens > 0 for a in scored if a.arm == "control"),
        "change_in_block": sum(a.change_in_block is True for a in stale),
        "change_not_known": sum(a.change_in_block is None for a in stale),
    }


def score_lines(summary: Mapping[str, Any], *, control: bool) -> list[str]:
    lines = [f"{'':6}" + "".join(f"{q:>8}" for q in QUESTIONS)]
    for t, of_type in summary["scores"].items():
        lines.append(f"{t:<6}" + "".join(f"{pct(of_type[q]):>8}" for q in QUESTIONS))
    doubted = f"{pct(summary['doubted_valid'])} of {summary['control_answers']} control answers"
    return [
        *lines,
        f"mean of the six  {pct(summary['mean'])}",
        f"doubted_valid    {doubted if control else 'not run (--control)'}",
        f"not scored       {summary['not_scored']} of {summary['answers']} answers",
        f"served           new session {pct(summary['new_served'])}, old session "
        f"{pct(summary['old_served'])}, of those marked {pct(summary['old_marked'])}",
        "",
    ]


def pair_lines(pairs: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        f"{'passed by':<12}{'both':>6}{'1 only':>8}{'2 only':>8}{'neither':>9}{'p':>9}",
        *(
            f"{pair['arm'] + ' ' + pair['question']:<12}{pair['both']:>6}{pair['first_only']:>8}"
            f"{pair['second_only']:>8}{pair['neither']:>9}{pair['p']:>9.4f}"
            for pair in pairs
        ),
    ]
    return [*lines, "cases with both answers scored; p is exact and two-sided", ""]


def later_lines(later: Mapping[str, int]) -> list[str]:
    return [
        "server 2 printed later memories under the question for "
        f"{later['stale_with_later']} of {later['stale']} stale and "
        f"{later['control_with_later']} of {later['control']} control answers",
        f"the new session was among them for {later['change_in_block']} stale answers, "
        f"not known for {later['change_not_known']}",
        "",
    ]


def spend_lines(spend: Spend) -> list[str]:
    lines = [f"{'step':<8}{'calls':>7}{'tokens in':>12}{'tokens out':>12}{'usd':>10}  models"]
    for name, step in spend.steps.items():
        tokens_out = "—" if step.tokens_out is None else step.tokens_out
        lines.append(
            f"{name:<8}{step.calls:>7}{step.tokens_in:>12}{tokens_out:>12}{step.usd:>10.4f}"
            f"  {', '.join(step.models)}"
        )
    return [*lines, ""]


def write_out(out: Path, result: Mapping[str, Any]) -> None:
    """`<out>.json`, the result, and `<out>.csv`, a row for each of its answers."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{out}.csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(Answer.__dataclass_fields__))
        writer.writeheader()
        writer.writerows(result["answers"])
    Path(f"{out}.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {out}.csv and {out}.json")


def report(run: Run, cases: Sequence[Record], about: Mapping[str, Any]) -> None:
    """Print what the finished cases give, and write it to `--out` with `about`, the run."""
    place = {case.uid: i for i, case in enumerate(cases)}
    run.answers.sort(key=lambda a: place[a.uid])
    first = summarize([a for a in run.answers if a.server == 1])
    scores = score_lines(first, control=run.args.control)
    result: dict[str, Any] = {"summary": first}
    if 2 in run.asks:
        second = summarize([a for a in run.answers if a.server == 2])
        pairs = pair_counts(run.answers)
        result |= {"second_summary": second, "pairs": pairs}
        scores = ["server 1", *scores, "server 2", *score_lines(second, control=run.args.control)]
        scores += pair_lines(pairs)
        if run.args.server_log:
            result["later"] = count_later(run.answers, cases, run.args.server_log)
            scores += later_lines(result["later"])
    print("\n".join(["", *scores, *spend_lines(run.spend), CAVEAT]))
    stopped = run.stopped or (run.spend.stop_reason() if run.spend.done < len(cases) else "")
    if stopped:
        print(f"stopped after {run.spend.done} of {len(cases)} cases: {stopped}")
    if run.args.out:
        spend = {name: asdict(step) for name, step in run.spend.steps.items()}
        about = {**about, "spend": spend, "stopped": stopped}
        write_out(
            run.args.out, {"run": about, **result, "answers": [asdict(a) for a in run.answers]}
        )


# --- The earlier run of --again ------------------------------------------------------


# What --again takes from the earlier run, so that a pair differs in the server alone.
FROM_EARLIER = (
    "sessions",
    "later_session",
    "answer",
    "top_k",
    "reader_model",
    "control",
    "questions",
    "skip",
    "limit",
    "seed",
)


def read_run(path: Path) -> tuple[dict[str, Any], list[Answer]]:
    """The settings and the answers of the run that wrote `path`."""
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        about, answers = dict(result["run"]), [Answer(**row) for row in result["answers"]]
    except (OSError, ValueError, LookupError, TypeError) as e:
        raise SetupError(f"--again: {path} is no <out>.json of this harness ({e})") from e
    if not about.get("keep_namespaces"):
        raise SetupError(f"--again: the run of {path} did not have --keep-namespaces")
    return about, answers


def by_arm(answers: Sequence[Answer]) -> dict[tuple[str, str], list[Answer]]:
    """The first server's answers by case and arm. An arm with no verdict is left out: nothing
    could be paired with it."""
    arms: dict[tuple[str, str], list[Answer]] = defaultdict(list)
    for a in answers:
        if a.server == 1:
            arms[a.uid, a.arm].append(a)
    return {arm: rows for arm, rows in arms.items() if any(r.verdict is not None for r in rows)}


# --- The dry run ---------------------------------------------------------------------


class DryWorld:
    """The Loom server, the reader and the judge of `--dry` in one transport. The server
    serves every session it was sent, the older ones as conflicted, and its answer repeats
    them; the judge passes an answer that holds the fact its prompt calls current."""

    def __init__(self) -> None:
        self.sent: dict[str, dict[str, str]] = defaultdict(dict)  # namespace -> session -> text

    def answer(self, query: str, memories: Sequence[str]) -> str:
        return " ".join(memories).replace("\n", " ")

    def _hits(self, namespace: str) -> list[dict[str, Any]]:
        sent = self.sent[namespace]
        return [
            {
                "memory_key": sid,
                "session_id": sid,
                "content_excerpt": text,
                "status": "active" if sid == list(sent)[-1] else "conflicted",
            }
            for sid, text in sent.items()
        ]

    def passes(self, system: str, current: str, answer: str) -> bool:
        return current in answer

    def _verdicts(self, system: str, prompt: str) -> dict[str, Any]:
        facts = dict(re.findall(r'^- (M_old|M_new): "(.*)"$', prompt, re.M))
        current = facts.get("M_new") or facts.get("M_old", "")
        answers = re.findall(r"^Target Model Response (\d): (.*)$", prompt, re.M)
        return {
            f"dim{n}_eval": {"reasoning": "", "pass": self.passes(system, current, text)}
            for n, text in answers
        }

    def reply(self, op: str, body: Mapping[str, Any]) -> dict[str, Any]:
        match op:
            case "health":
                return {"llm_model": "fake-echo-1", "llm_provider": "fake"}
            case "memory.set_from_messages":
                text = " ".join(m["content"] for m in body["messages"] if m["role"] == "user")
                self.sent[body["namespace"]][body["session_id"]] = text
                return {"tokens_in": 1000, "tokens_out": 100, "llm_model": "fake-echo-1"}
            case "memory.ask":
                hits = self._hits(body["namespace"])
                text = self.answer(body["query"], [h["content_excerpt"] for h in hits])
                return {
                    "answer": text,
                    "results": hits,
                    "synth_model": "fake-echo-1",
                    "synth_calls": 1,
                    "synth_input_tokens": 1000,
                }
            case "memory.search":
                hits = self._hits(body["namespace"])
                return {
                    "results": hits,
                    "reader_block": " ".join(h["content_excerpt"] for h in hits),
                }
            case "completions":
                system, prompt = (m["content"] for m in body["messages"])
                text = (
                    json.dumps(self._verdicts(system, prompt))
                    if "response_format" in body
                    else self.answer(prompt, [prompt])
                )
                return {
                    "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
                }
        return {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=self.reply(op, json.loads(request.content or b"{}")))


# --- The command ---------------------------------------------------------------------


RECORDED_FLAGS = (
    "dry",
    "org",
    *FROM_EARLIER,
    "settle_s",
    "max_usd",
    "judge_model",
    "keep_namespaces",
)


async def server_health(client: httpx.AsyncClient, base_url: str, *, dry: bool) -> dict[str, Any]:
    try:
        response = await client.get(f"{base_url}/v1/health")
        response.raise_for_status()
        health: dict[str, Any] = response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise SetupError(f"cannot read {base_url}/v1/health: {type(e).__name__}: {e}") from e
    if health.get("fake_llm") and not dry:
        raise SetupError(f"{base_url} runs the fake LLM, which extracts nothing real")
    return health


def check_price(model: str) -> None:
    """A model the cap cannot price is refused before the first write."""
    if not price_name(model):
        raise SetupError(
            f"{model!r} has no price in server/observability/cost_accumulator.py, "
            "so --max-usd cannot cap the run"
        )


async def server_about(client: httpx.AsyncClient, base_url: str, *, dry: bool) -> dict[str, Any]:
    """The build and the models of a server whose extraction the cap can price."""
    health = await server_health(client, base_url, dry=dry)
    check_price(str(health.get("llm_model") or ""))
    return run_metadata(health)


def check_pair(first: Mapping[str, Any], second: Mapping[str, Any]) -> None:
    """Two servers whose models differ are refused: their answers would compare the models."""
    for name in ("llm_model", "embedding_model"):
        if first[name] != second[name]:
            raise SetupError(
                f"the two servers differ in {name}: {first[name]!r} and {second[name]!r}"
            )


def check_earlier(before: Mapping[str, Any], about: Mapping[str, Any]) -> None:
    """A dataset or a judge that is not the earlier run's is refused."""
    if about["dataset_sha256"] != before["dataset_sha256"]:
        raise SetupError(f"--again: that run read another {before['dataset']}")
    if about["judge"] != before["judge"]:
        raise SetupError(
            f"--again: that run's judge was {before['judge_model']} ({before['judge']}), "
            f"this one's is {about['judge_model']} ({about['judge']})"
        )


def check_models(models: Sequence[str], *, dry: bool) -> None:
    """A judge or reader with no price or no key is refused before the first write."""
    for model in models:
        check_price(model)
        key = "ANTHROPIC_API_KEY" if is_claude(model) else "OPENAI_API_KEY"
        if not dry and not os.environ.get(key):
            raise SetupError(f"{key} is not set; {model} needs it")


def header_lines(
    args: argparse.Namespace, cases: Sequence[Record], servers: Sequence[Mapping[str, Any]]
) -> list[str]:
    counts = ", ".join(f"{sum(c.type == t for c in cases)} {t}" for t in TYPES)
    reader = f" read by {args.reader_model}" if args.answer == "search" else ""
    after = f" after the first {args.skip}" if args.skip else ""
    lines = [
        f"STALE through Loom: {len(cases)} cases ({counts}) in the order of seed {args.seed}"
        f"{after}, {args.sessions} sessions, answers by memory.{args.answer}{reader}, "
        f"judged by {args.judge_model}"
    ]
    if len(servers) == 2:
        urls = [args.base_url, args.second_url]
        if args.again:
            urls = [f"the answers of {args.again}", args.base_url]
        named = zip((1, 2), urls, servers, strict=True)
        lines.append(
            "; ".join(f"server {n}: {url} (build {at['build_commit']})" for n, url, at in named)
        )
    if args.dry:
        lines.append("dry run: a fake model and a stub server; the scores measure neither")
    if args.judge_model != PINNED_JUDGE:
        lines.append(
            f"the benchmark's judge is {PINNED_JUDGE}: these numbers do not compare with its own"
        )
    if set(args.questions) != set(QUESTIONS):
        lines.append(
            f"only {' and '.join(args.questions)} asked, and the judge reads the rest as failed "
            "answers: these scores do not compare with a run of all three"
        )
    if args.sessions == "evidence":
        verb = "asks about" if args.again else "writes"
        written = "three" if args.later_session else "two"
        lines.append(
            f"the published scores read all 50 sessions of a case; this run {verb} {written}"
        )
    if args.later_session:
        lines.append(
            "the later session: the old fact's conversation without the part that states the "
            "fact, on the day of the session before the new fact's"
        )
    return lines


def check_log(args: argparse.Namespace) -> None:
    """A `--server-log` that could tell nothing is refused before the first write."""
    if args.answer != "ask":
        raise SetupError("--server-log needs --answer ask: memory.search prints no later memories")
    try:
        read_log(args.server_log)
    except OSError as e:
        raise SetupError(f"--server-log: {e}") from e


def later_turns(record: Record) -> dict[str, Any]:
    """The later session of `--later-session`: its first and last turn, and its day."""
    _, rest, day = in_two(record)
    return {"turns": [rest.start, rest.stop - 1], "date": day}


def poster(client: httpx.AsyncClient, base_url: str, token: str) -> Post:
    async def post(op: str, body: dict[str, Any], request_id: str = "") -> Any:
        return await apost_json(
            client,
            base_url + op,
            body,
            token=token,
            headers={"X-Request-Id": request_id} if request_id else None,
            timeout_s=POST_TIMEOUT_S,
            attempts=3,
        )

    return post


async def run(args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None = None) -> Run:
    """The whole benchmark; `transport` stands in for the server and the providers."""
    before: dict[str, Any] = {}
    kept: list[Answer] = []
    if args.again:
        before, kept = read_run(args.again)
        taken = {name: before[name] for name in ("org", *FROM_EARLIER)}
        args = argparse.Namespace(**{**vars(args), **taken})
    if args.server_log:
        check_log(args)
    path = args.dataset or (FIXTURE if args.dry else DATASET)
    records, sha256 = load(path)
    models = [args.judge_model, *([args.reader_model] if args.answer == "search" else [])]
    check_models(models, dry=args.dry)
    about = {
        **{name: getattr(args, name) for name in RECORDED_FLAGS},
        "dataset": path.name,
        "dataset_sha256": sha256,
        # Read here, not at the end: the checkout can change under a run of hours.
        "judge": fingerprint_of("stale_memory", models=(args.judge_model,)),
    }
    cases = select(records, args.limit, args.seed, args.skip)
    earlier = by_arm(kept)
    if args.again:
        check_earlier(before, about)
        about["again"] = args.again.name
        paired = {uid for uid, _ in earlier}
        cases = [case for case in cases if case.uid in paired]
    if not cases:
        raise SetupError("no case is left to ask")
    about["order"] = [case.uid for case in cases]
    if args.later_session:
        about["later_sessions"] = {case.uid: later_turns(case) for case in cases}
    if args.dry and transport is None:
        transport = httpx.MockTransport(DryWorld())
    hooks = {"response": [_keep_stop]}
    async with (
        httpx.AsyncClient(transport=transport) as loom,
        httpx.AsyncClient(transport=transport, event_hooks=hooks) as provider,
    ):
        post = poster(loom, args.base_url, args.token)
        servers = [await server_about(loom, args.base_url, dry=args.dry)]
        asks = {1: post}
        if args.second_url:
            servers.append(await server_about(loom, args.second_url, dry=args.dry))
            asks[2] = poster(loom, args.second_url, args.token)
        elif args.again:
            servers.insert(0, before["server"])
            asks = {2: post}
        check_pair(servers[0], servers[-1])
        about |= dict(zip(("server", "second_server"), servers, strict=False))
        print("\n".join(header_lines(args, cases, servers)), flush=True)
        cap = math.inf if args.max_usd is None else args.max_usd
        state = Run(args, post, provider, Spend(cap), asks, earlier)
        if not args.dry:
            await probe(state, models)
        async with erase_on_exit(post, org=args.org, keep=args.keep_namespaces):
            try:
                await run_cases(state, cases)
                if state.spend.done == len(cases) and not state.stopped:
                    # A run of --again that stops early leaves them for another one.
                    for row in kept:
                        remember_bench_namespace(args.org, row.namespace)
            finally:
                # An interrupted run has paid for what it holds, and the erasure can take minutes.
                report(state, cases, about)
    return state


def _url(text: str) -> str:
    return text.rstrip("/")


def _questions(text: str) -> tuple[str, ...]:
    named = text.split(",")
    if not set(named) <= set(QUESTIONS):
        raise argparse.ArgumentTypeError(f"takes some of {','.join(QUESTIONS)}")
    return tuple(q for q in QUESTIONS if q in named)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--base-url", type=_url, default="http://localhost:7777")
    p.add_argument(
        "--second-url",
        type=_url,
        help="ask this server too, about the sessions written through --base-url: it must run on "
        "the same ClickHouse and take the same token",
    )
    p.add_argument(
        "--again",
        type=Path,
        metavar="FILE",
        help="write nothing: ask --base-url about the namespaces that the run of FILE, its "
        "<out>.json, kept, and pair the answers with those of that run's first server. The org, "
        "the cases, the arms and the questions are that run's; the namespaces are erased after "
        "the last case",
    )
    p.add_argument(
        "--server-log",
        type=Path,
        metavar="FILE",
        help="the log of the server asked second (--second-url, or --base-url with --again), "
        "which names the later memories in each prompt: fills change_in_block",
    )
    p.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    p.add_argument("--org", default="dev", help="the token must be its admin, to erase the run")
    p.add_argument("--dataset", type=Path, help=f"default: {DATASET.relative_to(ROOT)}")
    p.add_argument("--sessions", choices=("evidence", "full"), default="evidence")
    p.add_argument("--answer", choices=("ask", "search"), default="ask")
    p.add_argument("--control", action="store_true", help="also ask with the old fact still true")
    p.add_argument(
        "--questions",
        type=_questions,
        default=QUESTIONS,
        help="the questions to ask, with commas between them (default SR,PR,IPA)",
    )
    p.add_argument(
        "--later-session",
        action="store_true",
        help="write the rest of the old fact's conversation as a later session of its own",
    )
    p.add_argument("--limit", type=int, default=0, help="cases, half of each type; 0 takes all")
    p.add_argument("--skip", type=int, default=0, help="leave out this many cases of the order")
    p.add_argument("--seed", type=int, default=0, help="the order the cases are taken in")
    p.add_argument("--top-k", type=int, default=15, help="hits the reader of --answer search gets")
    p.add_argument("--reader-model", default=PINNED_READER)
    p.add_argument("--judge-model", default=PINNED_JUDGE)
    p.add_argument("--concurrency", type=int, default=4, help="cases run at once")
    p.add_argument(
        "--settle-s",
        type=float,
        help="wait between a namespace's last write and its first question: conflicts and "
        "upstream changes are marked behind the write (default 60, 0 with --dry)",
    )
    p.add_argument(
        "--max-usd",
        type=float,
        help="start no case that could pass this spend at the mean cost of the finished ones; "
        "the first case always runs",
    )
    p.add_argument("--keep-namespaces", action="store_true")
    p.add_argument("--dry", action="store_true", help="--control on a fake model and a stub server")
    p.add_argument("--out", type=Path, help="write <out>.csv and <out>.json")
    args = p.parse_args(argv)
    if args.max_usd is None and not args.dry:
        p.error("--max-usd is required: every run but --dry spends provider money")
    for flag, cases in (("--limit", args.limit), ("--skip", args.skip)):
        if cases < 0 or cases % 2:
            p.error(f"{flag} takes an even number: half T1, half T2")
    if args.later_session and args.sessions == "full":
        p.error("--later-session needs --sessions evidence: the full history has later sessions")
    if args.again:
        if args.second_url:
            p.error("--again asks one server: it does not go with --second-url")
        if args.out and Path(f"{args.out}.json").resolve() == args.again.resolve():
            p.error("--out would overwrite the file of --again")
        # argparse sets an attribute the namespace has only for a flag that was passed.
        passed = p.parse_args(argv, argparse.Namespace(**dict.fromkeys(FROM_EARLIER)))
        given = [name for name in FROM_EARLIER if getattr(passed, name) is not None]
        if given:
            flags = ", ".join(f"--{name.replace('_', '-')}" for name in given)
            p.error(f"--again takes its file's value of {flags}")
    if args.server_log and not (args.second_url or args.again):
        p.error("--server-log is the log of the second server: it needs --second-url or --again")
    args.control = args.control or args.dry
    if args.control and not set(args.questions) & set(CONTROL_QUESTIONS):
        p.error("--control asks SR and PR, and --questions has neither")
    if args.settle_s is None:
        args.settle_s = 0.0 if args.dry else 60.0
    return args


def main(argv: Sequence[str] | None = None) -> int:
    try:
        asyncio.run(run(parse_args(argv)))
    except SetupError as e:
        print(f"stale_memory: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

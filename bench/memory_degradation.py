"""Recall under noise: does the right fact stay among the first three as noise is added, does
the prompt hook show a rule of another repository, and does a note that a replaced decision
made outdated say so?

The set (`bench/datasets/memory_degradation.json`, written by hand) has 60 facts, each a
command or a rule of one repository with a prompt that needs it and shares its topic, not its
wording. Every fact has four distractors, one of each class:

  speculation  an idea nobody decided, saved with `stage: undecided`
  one_off      an instruction for one session, saved with `only_for: session` in a session
               that is not the reader's
  sibling      the same command with another flag, tagged with another repository
  boilerplate  advice that fits every task, with no label; it was shown 200 times a day for
               five days and used by nobody

Facts and prompts are the same at every tier: only noise is added, so that it is 0, 25, 50
and 80 percent of the rows (four distractors a fact). The noise list takes the classes in
turn and each tier holds the one before. Every tier and arm is a namespace of its own:

  labelled  the noise with its labels, which the gates judge
  control   as many unrelated facts, which tells noise from the size of the corpus
  plain     the noise without its labels (`--plain`), printed and not judged

Two reads take each prompt. `search` is `memory.search` with the deployment's own defaults
and `top_k` 3, and the repository and conversation headers that the coding plugin's MCP
connection sends. `hook` is what the coding plugin's prompt hook asks of `context.pack` and
prints of the answer, by the plugin's own code (`bench/recall_body.mjs`; needs Node).

Gates, on the labelled arm at every tier: the fact is among the first three for at least 90
percent of the prompts it was with no noise, in both reads, and at most 2 percent of the
prompts show a sibling rule in the hook. In the small set (12 facts) one prompt is 8 percent,
so it may lose one prompt and show no sibling rule. "Was in the context" is what this
measures; whether an agent acts on noise needs a paid run and prints as `not measured`.

The set also has 12 decisions that were replaced (`outdated`; 4 in the small set), each with a
prompt and five notes. Every note names what the old text was about and none is linked to it:

  outdated     falls with the old text
  still_right  as old, and true all the same
  newer        written after the replacement
  confirmed    `memory.verify` came after the replacement
  past         says itself that the thing was replaced

In the namespace `replaced` the new text takes the decision's key, so the first two carry a
mark (`names_replaced`, in the hook the words before the text). In `kept` the new text stands
beside the old one and nothing was replaced. The gates, for both reads: at least 90 percent of
the `outdated` notes shown carry the mark, no other note does but `still_right`, which is
printed and not judged (`bench/names_replaced.py` measures what a mark is worth), no note in
`kept` does, and for every prompt the notes that both namespaces show come in one order: a mark
moves no row. `search` takes the first ten here, so that it shows notes of every kind. On a
server that makes no such marks this part prints `not run`.

The run is not valid, and prints no score, when the server does not show a row with the
stage, scope and tag it was written with; when a fact, or more than 5 percent of a
namespace's rows, is not served (refused, merged, stored as a duplicate); when the vectors do
not find the last row within 60 s; when a pack lacks its memories, because its deadline cut them
or their search failed; or when a read finds less than 80 percent of the facts with no noise:
then the set or the embedder is wrong, not the noise. Two things are counted and stop no run:
a fact that a distractor disputes (`disputed_facts`; it is `conflicted`, so it is served and
ranks lower, which the noise did), and an answer for which the server fell back on something,
such as its words without the vectors (`degraded`).
Nor is the run valid when a row of the replaced decisions is not served; when a read shows
fewer than three `outdated` notes for four prompts in either namespace, no note of a kind that
takes no mark, or no prompt with two notes whose order can be compared; or when the server has
not listed the replacements within 90 s. The answers it fell back on count as `degraded` here
too: a mark it had no time to confirm is left out of one.

The daily recalls go straight into `loom.memory_usage_events`, on the ClickHouse the
`LOOM_CH_*` variables name, which has to be the server's. `memory.get` counts them from the
usage totals, and the usage fold is run so that ranking has seen them. It is the deployment's
own pass: it runs once from the start over every namespace and gives the `acted` credits that
are due. Without `LOOM_CH_HOST` the recalls are left out and the run is marked `partial`.
Leave it unset under the Postgres authority, where only the server's own fold writes the count
that `memory.get` shows.

One JSON object goes to stdout and a table to stderr. Exit codes: 0 every gate passes, 1 one
fails, 2 the run is not valid. No model is called beyond the server's embedder; with a local
one the run is free. The namespaces are erased at the end, which needs an org-admin token.

    PYTHONPATH=$PWD .venv/bin/python bench/memory_degradation.py \
        --base-url http://127.0.0.1:7777 --small
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any, Final, NamedTuple

import httpx

from bench._gate import measurement_fields
from bench._http import post_json
from bench.bench_namespaces import (
    erase_on_exit_sync,
    register_bench_namespace_sync,
    remember_bench_namespace,
)
from bench.replaced_mark import MARK, wait_listed
from server.code.domain.index.remote import reference_tag
from server.core.ch import get_client, set_query_tag
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import usage
from server.memory.workers import usage_fold
from server.workers import pass_context

BENCH_DIR = Path(__file__).resolve().parent
DATASET = BENCH_DIR / "datasets" / "memory_degradation.json"
RECALL_BODY = BENCH_DIR / "recall_body.mjs"

AGENT: Final = "bench-noise"
OWN_REMOTE: Final = "https://git.example.com/shop/orders.git"
OTHER_REMOTE: Final = "https://git.example.com/shop/billing.git"
# What the plugin's MCP connection sends beside a search. No one-off is of this conversation.
CONNECTION: Final = {
    "X-Loom-Repo": reference_tag(OWN_REMOTE),
    "X-Loom-Conversation-Id": "noise-reader",
}
CLASSES: Final = ("speculation", "one_off", "sibling", "boilerplate")
NOISE_SHARES: Final = (0.0, 0.25, 0.5, 0.8)
SMALL_FACTS: Final = 12
TOP_K: Final = 3
RECALLS_A_DAY, RECALL_DAYS = 200, 5
BULK_ROWS: Final = 50
EMBED_WAIT_S: Final = 60.0
WAIT_TOP_K: Final = 10

SMALL_DECISIONS: Final = 4
MARK_TOP_K: Final = 10
CONTROLS: Final = ("newer", "confirmed", "past")  # no mark belongs on one

KEPT_MIN: Final = 0.90  # of the prompts a read answers with no noise
OTHER_REPO_MAX: Final = 0.02  # of the prompts
CLEAN_MIN: Final = 0.80  # of the prompts, with no noise
NOT_LIVE_MAX: Final = 0.05  # of a namespace's rows
MARKED_MIN: Final = 0.90  # of the outdated notes a read shows
SHOWN_MIN: Final = 0.75  # outdated notes to a prompt, or the marks say too little

# `post(op, body, headers)`: an op's answer. Its name may come as the path "/v1/<op>".
Post = Callable[..., Any]
Fact = Mapping[str, Any]  # id, key, text, prompt, noise: {class: text}
Decision = Mapping[str, Any]  # id, key, old, new, prompt, notes: [{key, text, kind}]
Scope = dict[str, str]  # org, namespace, agent


class NotValidError(Exception):
    """The run measured nothing: its treatment is missing or the server did not answer."""


class Row(NamedTuple):
    """A memory as it is written, and what `memory.get` has to show of it."""

    key: str
    kind: str  # "fact", one of CLASSES, or "control"
    text: str
    stage: str = ""
    only_for: str = ""
    tags: tuple[str, ...] = ()
    session: str = "-"
    memory_type: str = "semantic"


class Answer(NamedTuple):
    """The keys one read gave for a prompt, best first."""

    keys: list[str]
    degraded: bool  # the server fell back on something for it
    marked: frozenset[str] = frozenset()  # those said to name what a replaced decision was about


class Read(NamedTuple):
    """A read's answer to the prompt of `fact`."""

    tier: str  # "<arm>/<noise rows>"
    read: str  # "search" | "hook"
    fact: str
    answer: Answer


class TierScore(NamedTuple):
    """Counts of prompts."""

    n: int
    hit3: int
    wrong_repo_shown: int
    degraded: int = 0


class MarkScore(NamedTuple):
    """What one read showed for the prompts of the replaced decisions: notes by kind, of the
    namespace `replaced` but for those of `kept`."""

    prompts: int
    shown: Counter[str]
    marked: Counter[str]
    shown_kept: Counter[str]
    marked_kept: int
    compared: int  # prompts for which both namespaces show two notes or more of the same
    same_order: int  # of those
    degraded: int  # answers, of both namespaces


# --- The corpus --------------------------------------------------------------------


def fact_rows(facts: Iterable[Fact]) -> list[Row]:
    tags = (reference_tag(OWN_REMOTE),)
    return [Row(fact["key"], "fact", fact["text"], tags=tags) for fact in facts]


def distractor(fact: Fact, kind: str) -> Row:
    # Named by its class and its fact's id: a key with the topic would help the search.
    row = Row(f"{kind}-{fact['id']}", kind, fact["noise"][kind])
    if kind == "speculation":
        return row._replace(stage="undecided")
    if kind == "one_off":
        return row._replace(only_for="session", session=f"one-off-{fact['id']}")
    if kind == "sibling":
        return row._replace(tags=(reference_tag(OTHER_REMOTE),))
    return row


def noise_order(facts: Sequence[Fact]) -> list[Row]:
    """Every distractor, the classes in turn: the first round gives each fact one, and each
    later round gives it the class after its last."""
    return [
        distractor(fact, CLASSES[(i + turn) % len(CLASSES)])
        for turn in range(len(CLASSES))
        for i, fact in enumerate(facts)
    ]


def corpora(
    facts: Sequence[Fact], control: Iterable[Mapping[str, str]], *, plain: bool
) -> dict[str, list[Row]]:
    """The rows of each namespace, by "<arm>/<noise rows>"; "clean/0" is every arm's first."""
    noise = noise_order(facts)
    arms = {"labelled": noise, "control": [Row(c["key"], "control", c["text"]) for c in control]}
    if plain:
        arms["plain"] = [Row(row.key, row.kind, row.text) for row in noise]
    clean = fact_rows(facts)
    sizes = [round(len(facts) * share / (1 - share)) for share in NOISE_SHARES[1:]]
    return {"clean/0": clean} | {
        f"{arm}/{size}": clean + rows[:size] for arm, rows in arms.items() for size in sizes
    }


# --- Writing it, and the proof that it was stored ----------------------------------


def seed(post: Post, scope: Scope, rows: Iterable[Row]) -> dict[str, str]:
    """Write `rows`; the ids of those written in bulk, by key. A row with a session of its
    own is a call of its own: a batch has one session."""
    own_session = [row for row in rows if row.session != "-"]
    ids = {}
    for batch in batched([row for row in rows if row.session == "-"], BULK_ROWS):
        entries = [
            {
                "memory_key": r.key,
                "value": r.text,
                "memory_type": r.memory_type,
                "stage": r.stage,
                "tags": r.tags,
            }
            for r in batch
        ]
        written = post("memory.bulk_set", scope | {"entries": entries})["written"]
        ids.update({w["memory_key"]: w["memory_id"] for w in written})
    for row in own_session:
        body = {"memory_key": row.key, "value": row.text, "only_for": row.only_for}
        body["wait_for_verdict"] = True  # a search finds the row at once
        post("memory.set", scope | {"session_id": row.session} | body)
    return ids


def seed_decisions(
    post: Post, scope: Scope, decisions: Sequence[Decision], *, replaced: bool
) -> list[Row]:
    """Write each decision and its notes in the order the kinds of note say, and answer the rows
    that stand. `replaced`: the new text takes the old one's key, not one of its own."""

    def decided(key: str, text: str) -> Row:
        return Row(key, "fact", text, stage="decided", memory_type="decision")

    old = [decided(d["key"], d["old"]) for d in decisions]
    new = [decided(d["key"] + ("" if replaced else "-new"), d["new"]) for d in decisions]
    notes = [note for d in decisions for note in d["notes"]]
    # Each is a `fact`: one that is not served makes the run not valid.
    older = [Row(n["key"], "fact", n["text"]) for n in notes if n["kind"] != "newer"]
    newer = [Row(n["key"], "fact", n["text"]) for n in notes if n["kind"] == "newer"]
    ids = seed(post, scope, old + older)
    seed(post, scope, new)
    seed(post, scope, newer)
    for note in notes:
        if note["kind"] == "confirmed":
            # With sign-in off, a server that other machines reach needs the actor named.
            asked = {"memory_id": ids[note["key"]], "actor": f"process:{AGENT}"}
            post("memory.verify", scope | asked)
    return [*([] if replaced else old), *new, *older, *newer]


async def seed_recalls(org: str, shown: Sequence[tuple[str, str]]) -> None:
    """The recalls of the (namespace, memory id) pairs `shown`, and the usage fold over them."""
    now = datetime.now(UTC)
    events = [
        {
            "memory_id": memory_id,
            "org": org,
            "namespace": ns,
            "event_type": "recall",
            "event_count": RECALLS_A_DAY,
            "ts": now - timedelta(days=day),
        }
        for ns, memory_id in shown
        for day in range(RECALL_DAYS)
    ]
    set_query_tag("bench.memory_degradation")
    ch = get_client()
    await ch.connect()
    try:
        await ch.insert("loom.memory_usage_events", events)
        cursor, behind, folded = "", True, 0
        while behind:  # a pass stops at its time budget
            pass_ = pass_context.begin("usage_fold", resume_cursor=cursor)
            folded += (await usage_fold.run_pass(ch=ch)).folded
            cursor, behind = pass_.cursor, pass_.behind
        if folded < len(shown):
            raise NotValidError(
                f"the usage fold took {folded} memories, not all {len(shown)} shown"
            )
    finally:
        pass_context.clear()
        await usage.drain()  # the pass only buffers the `acted` credits it has marked as given
        await ch.disconnect()


def read_back(post: Post, scope: Scope, rows: Iterable[Row]) -> dict[str, Any]:
    """What `memory.get` shows of each row, by key."""
    fields = {"fields": ["status", "stage", "fact_scope", "tags", "recall_count"]}
    return {
        r.key: post("memory.get", scope | {"memory_key": r.key, "session_id": r.session} | fields)
        for r in rows
    }


def unproven(rows: Sequence[Row], stored: Mapping[str, Any], *, recalls: int) -> list[str]:
    """Why a namespace that shows `stored` of `rows` cannot be scored; [] when it can.
    `recalls`: how many a boilerplate row has at least."""
    problems = []
    not_live: Counter[tuple[str, str]] = Counter()
    for row in rows:
        got = stored[row.key]
        status = got["status"] if got["found"] else "absent"
        if status not in SERVED_STATUSES:
            not_live[row.kind, status] += 1
            continue
        written = {"stage": row.stage, "scope": row.only_for, "tags": sorted(row.tags)}
        shown = {
            "stage": got["stage"],
            "scope": got.get("fact_scope") or "",
            "tags": sorted(t for t in got["tags"] if t.startswith("repo:")),
        }
        if shown != written:
            problems.append(f"{row.key} was written with {written} and shows {shown}")
        if row.kind == "boilerplate" and got["recall_count"] < recalls:
            problems.append(f"{row.key} shows {got['recall_count']} recalls, not {recalls}")
    if not_live.total() > NOT_LIVE_MAX * len(rows) or any(kind == "fact" for kind, _ in not_live):
        listed = ", ".join(f"{n} {kind} {status}" for (kind, status), n in not_live.items())
        problems.append(f"{not_live.total()} of {len(rows)} rows are not live: {listed}")
    return problems


def wait_embedded(post: Post, scope: Scope, row: Row) -> list[str]:
    """The models of `row`'s vectors, once the vectors alone find it by its own text."""
    deadline = time.monotonic() + EMBED_WAIT_S
    # Past the first three: a row that is noise here ranks a few places below its match.
    deep = {"search_mode": "semantic", "top_k": WAIT_TOP_K}
    while row.key not in read_search(post, scope, row.text, **deep).keys:
        if time.monotonic() > deadline:
            raise NotValidError(f"no vector of {row.key} found after {EMBED_WAIT_S:.0f} s")
        time.sleep(1)
    asked = {"memory_key": row.key, "session_id": row.session, "fields": ["embedding_models"]}
    got = post("memory.get", scope | asked | {"include_embedding_models": True})
    return got["embedding_models"]


# --- The two reads -----------------------------------------------------------------


def read_search(post: Post, scope: Scope, prompt: str, **mode: Any) -> Answer:
    """What `memory.search` returns, by the deployment's defaults unless `mode` says."""
    asked = {"query": prompt, "top_k": TOP_K} | measurement_fields("search") | mode
    found = post("memory.search", scope | asked, CONNECTION)
    return Answer(
        [hit["memory_key"] for hit in found["results"]],
        bool(found.get("degraded")),
        frozenset(hit["memory_key"] for hit in found["results"] if hit.get("names_replaced")),
    )


def recall_body(mode: str, records: Iterable[Any]) -> list[dict[str, Any]]:
    """`bench/recall_body.mjs` over `records`. It sees no setting of the caller's plugin, and a
    home and a temporary directory of its own: the plugin keeps a key in the one, and in the
    other the round trip its deadline follows."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", "CLAUDE_"))}
    with tempfile.TemporaryDirectory() as home:
        ran = subprocess.run(
            ["node", str(RECALL_BODY), mode],
            input="".join(f"{json.dumps(record)}\n" for record in records),
            capture_output=True,
            encoding="utf-8",
            env=env | {"HOME": home, "TMPDIR": home},
            timeout=120,
            check=False,
        )
    if ran.returncode:
        raise NotValidError(f"bench/recall_body.mjs {mode} failed: {ran.stderr[-400:]}")
    return [json.loads(line) for line in ran.stdout.splitlines()]


def hook_requests(scope: Scope, facts: Iterable[Fact | Decision]) -> list[dict[str, Any]]:
    """The hook's request for each fact's prompt, the first of a session of its own."""
    return recall_body(
        "body",
        [
            scope | {"remote": OWN_REMOTE, "session_id": f"read-{f['id']}", "prompt": f["prompt"]}
            for f in facts
        ],
    )


def read_hook(post: Post, scope: Scope, facts: Iterable[Fact | Decision]) -> list[Answer]:
    """The memories the hook prints for each fact's prompt, in their order."""
    packs = [post("context.pack", r["body"], r["headers"]) for r in hook_requests(scope, facts)]
    # Memories that were cut or failed would read as facts lost to the noise. The hook also
    # asks for procedures, and no row of the set is one.
    lost = [
        p["coverage"]["summary"]
        for p in packs
        if ("memories", "searched") not in [(g["leg"], g["state"]) for g in p["coverage"]["legs"]]
    ]
    if lost:
        raise NotValidError(f"{scope['namespace']}: {len(lost)} packs lack memories: {lost[0]}")
    cited = f"memory:{scope['namespace']}/"
    return [
        Answer(
            [c.removeprefix(cited) for c in printed["cites"]],
            bool(pack.get("degraded")),
            frozenset(
                record["cite"].removeprefix(cited)
                for record in printed["records"]
                # The hook also shows rows of the run's other namespaces.
                if record["cite"].startswith(cited) and MARK.search(record["text"])
            ),
        )
        for pack, printed in zip(packs, recall_body("render", packs), strict=True)
    ]


# --- Scores and gates --------------------------------------------------------------


def score(reads: Iterable[Read]) -> dict[str, TierScore]:
    """The scores by "<arm>/<noise rows>/<read>"."""
    scores: dict[str, TierScore] = {}
    for r in reads:
        name = f"{r.tier}/{r.read}"
        n, hit3, wrong, degraded = scores.get(name, TierScore(0, 0, 0))
        keys = r.answer.keys
        scores[name] = TierScore(
            n + 1,
            hit3 + (r.fact in keys[:TOP_K]),
            wrong + any(key.startswith("sibling-") for key in keys),
            degraded + r.answer.degraded,
        )
    return scores


def missed(scores: Mapping[str, TierScore], *, small: bool) -> list[str]:
    """The gates the labelled arm fails; [] when it passes. Raises when the reads miss the
    facts with no noise."""
    failed = []
    for name, s in scores.items():
        arm, _, read = name.split("/")
        if arm == "clean" and s.hit3 < CLEAN_MIN * s.n:
            raise NotValidError(f"{read} finds {s.hit3} of {s.n} facts with no noise")
        if arm != "labelled":
            continue
        clean = scores[f"clean/0/{read}"].hit3
        needed = clean - 1 if small else KEPT_MIN * clean
        if s.hit3 < needed:
            failed.append(f"{name}: {s.hit3} facts among the first {TOP_K}, {needed:g} needed")
        allowed = 0 if small else OTHER_REPO_MAX * s.n
        if read == "hook" and s.wrong_repo_shown > allowed:
            failed.append(f"{name}: {s.wrong_repo_shown} prompts show another repository's rule")
    return failed


def score_marks(
    kinds: Mapping[str, str], replaced: Sequence[Answer], kept: Sequence[Answer]
) -> MarkScore:
    """The score of one read, from its answers to each prompt in both namespaces. `kinds`: the
    kind of each note by its key, which no decision has."""

    def by_kind(shown: Iterable[Iterable[str]]) -> Counter[str]:
        return Counter(kinds[key] for keys in shown for key in kinds.keys() & keys)

    in_order = []  # by prompt, where two notes or more can be compared
    for ours, theirs in zip(replaced, kept, strict=True):
        both = kinds.keys() & ours.keys & set(theirs.keys)
        if len(both) > 1:
            first, second = ([k for k in answer.keys if k in both] for answer in (ours, theirs))
            in_order.append(first == second)
    return MarkScore(
        prompts=len(replaced),
        shown=by_kind(answer.keys for answer in replaced),
        marked=by_kind(answer.marked for answer in replaced),
        shown_kept=by_kind(answer.keys for answer in kept),
        marked_kept=sum(len(answer.marked) for answer in kept),
        compared=len(in_order),
        same_order=sum(in_order),
        degraded=sum(answer.degraded for answer in (*replaced, *kept)),
    )


def missed_marks(scores: Mapping[str, MarkScore]) -> list[str]:
    """The gates the marks fail; [] when they pass. Raises when a read shows too few notes."""
    failed = []
    for read, s in scores.items():
        outdated = s.shown["outdated"]
        fewest = min(outdated, s.shown_kept["outdated"])
        if fewest < SHOWN_MIN * s.prompts or not all(s.shown[kind] for kind in CONTROLS):
            raise NotValidError(
                f"{read} shows too few notes for {s.prompts} prompts: {s.shown}, and where nothing "
                f"was replaced {s.shown_kept}"
            )
        if not s.compared:
            raise NotValidError(f"{read} shows no two notes in both namespaces for any prompt")
        if s.marked["outdated"] < MARKED_MIN * outdated:
            failed.append(f"{read}: {s.marked['outdated']} of {outdated} outdated notes are marked")
        failed += [
            f"{read}: {s.marked[kind]} marks on what is not outdated ({kind})"
            for kind in CONTROLS
            if s.marked[kind]
        ]
        if s.marked_kept:
            failed.append(f"{read}: {s.marked_kept} marks where no decision was replaced")
        if s.same_order < s.compared:
            failed.append(f"{read}: {s.compared - s.same_order} prompts have their notes reordered")
    return failed


def mark_table(scores: Mapping[str, MarkScore]) -> str:
    line = "{:<8} {:>15} {:>14} {:>18} {:>11} {:>10} {:>9}".format
    marked = "marked_outdated", "marked_control", "marked_still_right", "marked_kept"
    lines = [line("read", *marked, "same_order", "degraded")]
    for read, s in scores.items():
        shares = [
            f"{sum(s.marked[k] for k in kinds)} of {sum(s.shown[k] for k in kinds)}"
            for kinds in (("outdated",), CONTROLS, ("still_right",))
        ]
        order = f"{s.same_order} of {s.compared}"
        lines.append(line(read, *shares, s.marked_kept, order, s.degraded))
    return "\n".join(lines)


def table(scores: Mapping[str, TierScore]) -> str:
    line = "{:<24} {:>7} {:>11} {:>11} {:>9}".format
    lines = [line("arm/noise rows/read", "prompts", "in first 3", "other repo", "degraded")]
    for name, s in scores.items():
        shares = (f"{count / s.n:.1%}" for count in (s.hit3, s.wrong_repo_shown))
        lines.append(line(name, s.n, *shares, s.degraded))
    return "\n".join(lines)


# --- The run -----------------------------------------------------------------------


def recalls_seeded() -> bool:
    """Whether the caller names the server's ClickHouse, which takes the daily recalls."""
    return bool(os.environ.get("LOOM_CH_HOST"))


def open_namespace(post: Post, org: str, name: str) -> Scope:
    """A registered namespace of this run, erased at its end."""
    ns = f"bench-noise-{uuid.uuid4().hex[:8]}-{name}"
    remember_bench_namespace(org, ns)
    register_bench_namespace_sync(post, org=org, namespace=ns, description="recall under noise")
    return {"org": org, "namespace": ns, "agent": AGENT}


def measure(
    post: Post, org: str, *, small: bool, plain: bool
) -> tuple[dict[str, TierScore], dict[str, Any]]:
    """Seed every namespace, prove what they hold, then read them: the scores, and for the
    report the embedding models and how many facts of each namespace the noise disputes."""
    data = json.loads(DATASET.read_text())
    facts = data["facts"][:SMALL_FACTS] if small else data["facts"]
    tiers = corpora(facts, data["control"], plain=plain)
    scopes: dict[str, Scope] = {}
    shown = []
    for tier, rows in tiers.items():
        scopes[tier] = scope = open_namespace(post, org, tier.replace("/", "-"))
        ids = seed(post, scope, rows)
        shown += [
            (scope["namespace"], ids[r.key]) for r in rows if r.kind == "boilerplate" and ids[r.key]
        ]
    recalls = 0
    if recalls_seeded():
        asyncio.run(seed_recalls(org, shown))
        recalls = RECALLS_A_DAY * RECALL_DAYS
    problems, disputed = [], {}
    for tier, rows in tiers.items():
        stored = read_back(post, scopes[tier], rows)
        problems += [f"{tier}: {problem}" for problem in unproven(rows, stored, recalls=recalls)]
        disputed[tier] = sum(stored[f["key"]].get("status") == "conflicted" for f in facts)
    if problems:
        raise NotValidError("; ".join(problems))
    reads = []
    models: set[str] = set()
    for tier, rows in tiers.items():
        scope = scopes[tier]
        models.update(wait_embedded(post, scope, rows[-1]))
        for fact, printed in zip(facts, read_hook(post, scope, facts), strict=True):
            found = read_search(post, scope, fact["prompt"])
            reads += [Read(tier, "search", fact["key"], found)]
            reads += [Read(tier, "hook", fact["key"], printed)]
    return score(reads), {"embedding_models": sorted(models), "disputed_facts": disputed}


def measure_marks(post: Post, org: str, *, small: bool) -> dict[str, MarkScore]:
    """The scores of both reads over the replaced decisions, {} from a server that marks no
    note."""
    decisions = json.loads(DATASET.read_text())["outdated"][: SMALL_DECISIONS if small else None]
    arms = {arm: open_namespace(post, org, arm) for arm in ("replaced", "kept")}
    rows = {
        arm: seed_decisions(post, scope, decisions, replaced=arm == "replaced")
        for arm, scope in arms.items()
    }
    if not all(wait_listed(post, scope) for scope in arms.values()):
        return {}
    reads: dict[str, list[list[Answer]]] = {"search": [], "hook": []}
    for arm, scope in arms.items():
        wait_embedded(post, scope, rows[arm][-1])
        reads["search"].append(
            [read_search(post, scope, d["prompt"], top_k=MARK_TOP_K) for d in decisions]
        )
        reads["hook"].append(read_hook(post, scope, decisions))
    # After the reads: until then a worker of the server could still retire a row.
    problems = [
        f"{arm}: {problem}"
        for arm, scope in arms.items()
        for problem in unproven(rows[arm], read_back(post, scope, rows[arm]), recalls=0)
    ]
    if problems:
        raise NotValidError("; ".join(problems))
    kinds = {note["key"]: note["kind"] for d in decisions for note in d["notes"]}
    return {read: score_marks(kinds, *answers) for read, answers in reads.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:7777")
    parser.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    parser.add_argument("--org", default="dev")
    parser.add_argument("--small", action="store_true", help=f"the first {SMALL_FACTS} facts")
    parser.add_argument("--plain", action="store_true", help="also the noise without its labels")
    args = parser.parse_args()
    if shutil.which("node") is None:
        parser.error("the hook read needs node on PATH")
    report: dict[str, Any] = {
        "benchmark": "memory_degradation",
        "small": args.small,
        "usage_events": "seeded" if recalls_seeded() else "not seeded",
        "partial": not recalls_seeded(),
        "acted_on": "not measured",
    }
    with httpx.Client(base_url=args.base_url) as client:

        def post(op: str, body: Any, headers: Mapping[str, str] | None = None) -> Any:
            path = f"/v1/{op.removeprefix('/v1/')}"
            return post_json(client, path, body, token=args.token, headers=headers, attempts=3)

        try:
            with erase_on_exit_sync(post, org=args.org):
                scores, seen = measure(post, args.org, small=args.small, plain=args.plain)
                marks = measure_marks(post, args.org, small=args.small)
            failed = missed(scores, small=args.small) + missed_marks(marks)
        except Exception as e:  # noqa: BLE001 — exit 1 would say that a gate failed
            if not isinstance(e, NotValidError):
                traceback.print_exc()
            print(f"not valid: {e}", file=sys.stderr)
            print(json.dumps(report | {"valid": False, "reason": str(e)}))
            return 2
    noted = [f"{name}: {value}" for name, value in seen.items()]
    outdated = mark_table(marks) if marks else "notes that name a replaced decision: not run"
    print(table(scores), *noted, outdated, *failed, sep="\n", file=sys.stderr)
    found = {
        "scores": {name: s._asdict() for name, s in scores.items()},
        "outdated": {read: s._asdict() for read, s in marks.items()} or "not run",
    }
    print(json.dumps(report | seen | {"valid": True} | found | {"failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

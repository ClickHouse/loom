"""Recall under noise: does the right fact stay among the first three as noise is added, and
does the prompt hook show a rule of another repository?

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
and `top_k` 3. `hook` is what the coding plugin's prompt hook asks of `context.pack` and
prints of the answer, by the plugin's own code (`bench/recall_body.mjs`; needs Node).

Gates, on the labelled arm at every tier: the fact is among the first three for at least 90
percent of the prompts it was with no noise, in both reads, and at most 2 percent of the
prompts show a sibling rule in the hook. In the small set (12 facts) one prompt is 8 percent,
so it may lose one prompt and show no sibling rule. "Was in the context" is what this
measures; whether an agent acts on noise needs a paid run and prints as `not measured`.

The run is not valid, and prints no score, when the server does not show a row with the
stage, scope and tag it was written with; when a fact, or more than 5 percent of a
namespace's rows, is not served (refused, merged, stored as a duplicate); when the vectors do
not find the last row within 60 s; or when a read finds less than 80 percent of the facts
with no noise: then the set or the embedder is wrong, not the noise. A fact that a distractor
disputes (`conflicted`) is served and ranks lower. The noise did that, so it is counted
(`disputed_facts`) and stops no run.

The daily recalls go straight into `loom.memory_usage_events`, and the usage fold run here
counts them, on the ClickHouse the `LOOM_CH_*` variables name, which has to be the server's.
Without `LOOM_CH_HOST` they are left out and the run is marked `partial`.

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
from server.code.domain.index.remote import repo_tag
from server.core.ch import get_client, set_query_tag
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.workers import usage_fold
from server.workers import pass_context

BENCH_DIR = Path(__file__).resolve().parent
DATASET = BENCH_DIR / "datasets" / "memory_degradation.json"
RECALL_BODY = BENCH_DIR / "recall_body.mjs"

AGENT: Final = "bench-noise"
OWN_REMOTE: Final = "https://git.example.com/shop/orders.git"
OTHER_REMOTE: Final = "https://git.example.com/shop/billing.git"
CLASSES: Final = ("speculation", "one_off", "sibling", "boilerplate")
NOISE_SHARES: Final = (0.0, 0.25, 0.5, 0.8)
SMALL_FACTS: Final = 12
TOP_K: Final = 3
RECALLS_A_DAY, RECALL_DAYS = 200, 5
BULK_ROWS: Final = 50
EMBED_WAIT_S: Final = 60.0

KEPT_MIN: Final = 0.90  # of the prompts a read answers with no noise
OTHER_REPO_MAX: Final = 0.02  # of the prompts
CLEAN_MIN: Final = 0.80  # of the prompts, with no noise
NOT_LIVE_MAX: Final = 0.05  # of a namespace's rows

# `post(op, body, headers)`: an op's answer. Its name may come as the path "/v1/<op>".
Post = Callable[..., Any]
Fact = Mapping[str, Any]  # id, key, text, prompt, noise: {class: text}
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


class Read(NamedTuple):
    """The keys one read gave for a fact's prompt, best first."""

    tier: str  # "<arm>/<noise rows>"
    read: str  # "search" | "hook"
    fact: str
    keys: list[str]


class TierScore(NamedTuple):
    """Counts of prompts."""

    n: int
    hit3: int
    wrong_repo_shown: int


# --- The corpus --------------------------------------------------------------------


def fact_rows(facts: Iterable[Fact]) -> list[Row]:
    tags = (repo_tag(OWN_REMOTE),)
    return [Row(fact["key"], "fact", fact["text"], tags=tags) for fact in facts]


def distractor(fact: Fact, kind: str) -> Row:
    # Named by its class and its fact's id: a key with the topic would help the search.
    row = Row(f"{kind}-{fact['id']}", kind, fact["noise"][kind])
    if kind == "speculation":
        return row._replace(stage="undecided")
    if kind == "one_off":
        return row._replace(only_for="session", session=f"one-off-{fact['id']}")
    if kind == "sibling":
        return row._replace(tags=(repo_tag(OTHER_REMOTE),))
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
            {"memory_key": r.key, "value": r.text, "stage": r.stage, "tags": r.tags} for r in batch
        ]
        written = post("memory.bulk_set", scope | {"entries": entries})["written"]
        ids.update({w["memory_key"]: w["memory_id"] for w in written})
    for row in own_session:
        body = {"memory_key": row.key, "value": row.text, "only_for": row.only_for}
        post("memory.set", scope | {"session_id": row.session} | body)
    return ids


async def seed_recalls(org: str, shown: Iterable[tuple[str, str]]) -> None:
    """The recalls of the (namespace, memory id) pairs `shown`, and the fold that counts them."""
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
        cursor, behind = "", True
        while behind:  # a pass stops at its time budget
            pass_ = pass_context.begin("usage_fold", resume_cursor=cursor)
            await usage_fold.run_pass(ch=ch)
            cursor, behind = pass_.cursor, pass_.behind
    finally:
        pass_context.clear()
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


def wait_embedded(post: Post, scope: Scope, row: Row) -> None:
    """Return once the vectors alone find `row` by its own text."""
    deadline = time.monotonic() + EMBED_WAIT_S
    while row.key not in read_search(post, scope, row.text, search_mode="semantic"):
        if time.monotonic() > deadline:
            raise NotValidError(f"no vector of {row.key} found after {EMBED_WAIT_S:.0f} s")
        time.sleep(1)


# --- The two reads -----------------------------------------------------------------


def read_search(post: Post, scope: Scope, prompt: str, **mode: str) -> list[str]:
    """The keys `memory.search` returns, by the deployment's defaults unless `mode` says."""
    asked = {"query": prompt, "top_k": TOP_K} | measurement_fields("search") | mode
    return [hit["memory_key"] for hit in post("memory.search", scope | asked)["results"]]


def recall_body(mode: str, records: Iterable[Any]) -> list[dict[str, Any]]:
    """`bench/recall_body.mjs` over `records`. It sees no setting of the caller's plugin, and a
    home of its own: the plugin keeps a key there."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", "CLAUDE_"))}
    with tempfile.TemporaryDirectory() as home:
        ran = subprocess.run(
            ["node", str(RECALL_BODY), mode],
            input="".join(f"{json.dumps(record)}\n" for record in records),
            capture_output=True,
            encoding="utf-8",
            env=env | {"HOME": home},
            timeout=120,
            check=False,
        )
    if ran.returncode:
        raise NotValidError(f"bench/recall_body.mjs {mode} failed: {ran.stderr[-400:]}")
    return [json.loads(line) for line in ran.stdout.splitlines()]


def hook_requests(scope: Scope, facts: Iterable[Fact]) -> list[dict[str, Any]]:
    """The hook's request for each fact's prompt, the first of a session of its own."""
    return recall_body(
        "body",
        [
            scope | {"remote": OWN_REMOTE, "session_id": f"read-{f['id']}", "prompt": f["prompt"]}
            for f in facts
        ],
    )


def read_hook(post: Post, scope: Scope, facts: Iterable[Fact]) -> list[list[str]]:
    """The keys of the memories the hook prints for each fact's prompt, in their order."""
    packs = [post("context.pack", r["body"], r["headers"]) for r in hook_requests(scope, facts)]
    cited = f"memory:{scope['namespace']}/"
    return [
        [cite.removeprefix(cited) for cite in printed["cites"]]
        for printed in recall_body("render", packs)
    ]


# --- Scores and gates --------------------------------------------------------------


def score(reads: Iterable[Read]) -> dict[str, TierScore]:
    """The scores by "<arm>/<noise rows>/<read>"."""
    scores: dict[str, TierScore] = {}
    for r in reads:
        name = f"{r.tier}/{r.read}"
        n, hit3, wrong = scores.get(name, TierScore(0, 0, 0))
        shown_other = any(key.startswith("sibling-") for key in r.keys)
        scores[name] = TierScore(n + 1, hit3 + (r.fact in r.keys[:TOP_K]), wrong + shown_other)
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


def table(scores: Mapping[str, TierScore]) -> str:
    lines = [f"{'arm/noise rows/read':<24} {'prompts':>7} {'in first 3':>11} {'other repo':>11}"]
    lines += [
        f"{name:<24} {s.n:>7} {s.hit3 / s.n:>11.1%} {s.wrong_repo_shown / s.n:>11.1%}"
        for name, s in scores.items()
    ]
    return "\n".join(lines)


# --- The run -----------------------------------------------------------------------


def recalls_seeded() -> bool:
    """Whether the caller names the server's ClickHouse, which takes the daily recalls."""
    return bool(os.environ.get("LOOM_CH_HOST"))


def measure(
    post: Post, org: str, *, small: bool, plain: bool
) -> tuple[dict[str, TierScore], dict[str, int]]:
    """Seed every namespace, prove what they hold, then read them: the scores, and how many
    facts of each namespace the noise disputes."""
    data = json.loads(DATASET.read_text())
    facts = data["facts"][:SMALL_FACTS] if small else data["facts"]
    tiers = corpora(facts, data["control"], plain=plain)
    run = f"bench-noise-{uuid.uuid4().hex[:8]}"
    scopes: dict[str, Scope] = {}
    shown = []
    for tier, rows in tiers.items():
        ns = f"{run}-{tier.replace('/', '-')}"
        scopes[tier] = scope = {"org": org, "namespace": ns, "agent": AGENT}
        remember_bench_namespace(org, ns)
        register_bench_namespace_sync(post, org=org, namespace=ns, description="recall under noise")
        ids = seed(post, scope, rows)
        shown += [(ns, ids[r.key]) for r in rows if r.kind == "boilerplate" and ids[r.key]]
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
    for tier, rows in tiers.items():
        scope = scopes[tier]
        wait_embedded(post, scope, rows[-1])
        for fact, printed in zip(facts, read_hook(post, scope, facts), strict=True):
            found = read_search(post, scope, fact["prompt"])
            reads += [Read(tier, "search", fact["key"], found)]
            reads += [Read(tier, "hook", fact["key"], printed)]
    return score(reads), disputed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:7777")
    parser.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    parser.add_argument("--org", default="dev")
    parser.add_argument("--small", action="store_true", help=f"the first {SMALL_FACTS} facts")
    parser.add_argument("--plain", action="store_true", help="also the noise without its labels")
    args = parser.parse_args()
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
                scores, disputed = measure(post, args.org, small=args.small, plain=args.plain)
            failed = missed(scores, small=args.small)
        except Exception as e:  # noqa: BLE001 — exit 1 would say that a gate failed
            if not isinstance(e, NotValidError):
                traceback.print_exc()
            print(f"not valid: {e}", file=sys.stderr)
            print(json.dumps(report | {"valid": False, "reason": str(e)}))
            return 2
    print(table(scores), f"facts in dispute: {disputed}", *failed, sep="\n", file=sys.stderr)
    counts = {name: s._asdict() for name, s in scores.items()}
    result = {"valid": True, "scores": counts, "disputed_facts": disputed, "failed": failed}
    print(json.dumps(report | result))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

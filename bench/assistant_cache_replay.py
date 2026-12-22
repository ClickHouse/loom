"""What prompt caching saves the answer loop: the same questions answered with its stable
prefix marked cacheable and without, on one server, priced from the cost ledger.

Run it only on the owner's request: it spends model money (40 answers, two more with
`--pair`) and changes two deployment-wide settings while it runs, so never on a shared
deployment without its owner's say. It measures the routes that take explicit cache
markers (`anthropic`, `bedrock`). On a route that caches a stable prefix by itself
(`openai`, `vertex`, `local`) both arms would read the provider's cache and measure
nothing, so on any other `assistant_provider` it stops before the first answer with
`withheld`.

Protocol. Each arm seeds a throwaway namespace (`bench_namespaces.erase_on_exit`) with
the 30 synthetic documents of `bench/fixtures/assistant_cache_replay/corpus.jsonl`. The
run sets `assistant_prompt_cache_ttl` to `5m`, the lifetime the cost verdict assumes (a
`1h` write costs more). The `uncached` arm runs first with `assistant_prompt_cache` set to
false, then the `cached` arm with it true. Each setting is set through
`POST /v1/admin/settings.set` and confirmed in force by `/v1/admin/settings.list` after
one override refresh interval (`runtime_overrides_refresh_seconds`). An arm asks the 20
questions of `questions.jsonl` in order, one at a time, through `POST /v1/assistant.ask`.
Its cost per answer is the `total_cost_usd` of `cost.summary` over its namespace for
`operation: assistant.ask`, divided by its answers. A question matches its golden answer
when the answer's `support` equals the golden one and every golden ref is among the
answer's verified citation refs.

Verdict: `pass` when the cached arm's mean cost is at least `--min-saving` (0.3) below
the uncached arm's and it matches at least as many questions as the uncached arm less
one; `fail` otherwise; `withheld` when a question errored in either arm, or when the
route takes no cache markers. Exit code 0 on `pass`, 1 on `fail`, 3 on `withheld`.

`--pair` adds a check of the mechanism with caching on, in a third namespace: a greeting,
then a question within five minutes, both opening with the same tools and system block.
The greeting leaves its whole prefix cached, what it read from the cache plus what it
wrote, and the check passes when the question's cache read is at least `--pair-share`
(0.8) of it. It is withheld when the greeting cached nothing, or when either answer took
more than one model turn, since a later turn reads what its own answer's first turn
wrote. The counts are read from the answers' ledger rows
(`args['out_cache_read_tokens']`, `args['out_cache_write_tokens']` and `llm_calls` of
`agent_events`) through ClickHouse's HTTP interface, read-only (`--ch-url`, `--ch-user`,
`--ch-database`, by default `LOOM_CH_DATABASE` or `loom`, and the password in
`LOOM_CH_PASSWORD`). The run reads that table once before its first answer, so a wrong
address, credential or database stops it before it spends.

Both settings are put back as they were before the run, however it ends: an override set
again, else cleared; a failure prints the command that puts it back.

Run:

    PYTHONPATH=$PWD .venv/bin/python bench/assistant_cache_replay.py \\
        --url "$LOOM_BASE_URL" --token-file <admin token file> --org <org> \\
        [--pair --ch-url https://<clickhouse>:8443]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

import httpx

from bench._http import post_json
from bench.bench_namespaces import (
    erase_on_exit_sync,
    register_bench_namespace_sync,
    remember_bench_namespace,
)
from bench.ch_cost_by_op import DATABASE_RE, ch_rows
from server.llm.agent import CACHE_MARKER_PROVIDERS

FIXTURE: Final = Path(__file__).resolve().parent / "fixtures" / "assistant_cache_replay"
CACHE: Final = "assistant_prompt_cache"
TTL: Final = "assistant_prompt_cache_ttl"
PROVIDER: Final = "assistant_provider"
REFRESH: Final = "runtime_overrides_refresh_seconds"
# How long the run waits for the ledger rows of an arm's answers to be written.
LEDGER_WAIT_S: Final = 120.0
GREETING: Final = "hello"

Verdict = Literal["pass", "fail", "withheld"]
# The run's verdict is the worst of its checks'.
_SEVERITY: Final[tuple[Verdict, ...]] = ("pass", "withheld", "fail")
_EXIT: Final[dict[Verdict, int]] = {"pass": 0, "fail": 1, "withheld": 3}
Post = Callable[[str, dict[str, Any]], Any]


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    support: str  # the golden support: supported, unsupported, unchecked or none
    refs: tuple[str, ...]  # the source URIs a matching answer cites, each verified


@dataclass(frozen=True)
class Arm:
    name: str
    answers: int
    errors: int
    matches: int
    cost_usd: float

    @property
    def mean_cost(self) -> float:
        return self.cost_usd / self.answers if self.answers else 0.0


def load_fixture(root: Path = FIXTURE) -> tuple[list[dict[str, Any]], list[Question]]:
    """The corpus documents and the golden questions."""

    def rows(name: str) -> list[dict[str, Any]]:
        lines = (root / name).read_text().splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    questions = [
        Question(q["id"], q["question"], q["support"], tuple(q["refs"]))
        for q in rows("questions.jsonl")
    ]
    return rows("corpus.jsonl"), questions


def matches(answer: Mapping[str, Any], question: Question) -> bool:
    """Whether `answer` (an `assistant.ask` reply) has the golden support and cites every
    golden ref with a verified citation."""
    verified = {c["ref"] for c in answer.get("citations") or [] if c.get("verified")}
    return answer.get("support") == question.support and set(question.refs) <= verified


def verdict(cached: Arm, uncached: Arm, *, min_saving: float = 0.3) -> Verdict:
    """`withheld` when either arm has an error or no answer; `pass` when the cached arm
    costs at least `min_saving` less per answer and matches at least as many questions as
    the uncached arm less one; `fail` otherwise."""
    if cached.errors or uncached.errors or not cached.answers or not uncached.answers:
        return "withheld"
    cheaper = cached.mean_cost <= (1 - min_saving) * uncached.mean_cost
    return "pass" if cheaper and cached.matches >= uncached.matches - 1 else "fail"


class Counts(NamedTuple):
    """An answer's ledger row: its prompt-cache reads and writes, and its model calls."""

    cache_read: int
    cache_write: int
    model_calls: int


def pair_verdict(greeting: Counts, question: Counts, *, share: float = 0.8) -> Verdict:
    """`pass` when the question read at least `share` of the prefix the greeting had cached,
    what it read plus what it wrote; `withheld` when the greeting cached nothing, or when
    either answer took more than one model turn, as a later turn reads what its own
    answer's first turn wrote."""
    cached = greeting.cache_read + greeting.cache_write
    if cached <= 0 or greeting.model_calls != 1 or question.model_calls != 1:
        return "withheld"
    return "pass" if question.cache_read >= share * cached else "fail"


class Ledger(NamedTuple):
    """Where the answers' ledger rows are read: ClickHouse's HTTP interface, read-only."""

    url: str
    user: str
    password: str
    database: str


class Server:
    def __init__(self, client: httpx.Client, url: str, token: str, org: str) -> None:
        self.client, self.url, self.token, self.org = client, url.rstrip("/"), token, org

    def post(self, path: str, body: dict[str, Any], *, timeout_s: float = 120.0) -> Any:
        return post_json(
            self.client, f"{self.url}{path}", body, token=self.token, timeout_s=timeout_s
        )

    def setting(self, name: str) -> dict[str, Any]:
        rows = self.post("/v1/admin/settings.list", {"prefix": name})["settings"]
        (row,) = [r for r in rows if r["name"] == name]
        return dict(row)

    def set_in_force(self, name: str, value: Any) -> None:
        """Set `name` and return once every process has it: one override refresh interval
        after the answering process shows it."""
        self.post("/v1/admin/settings.set", {"name": name, "value": value})
        time.sleep(max(1.0, float(self.setting(REFRESH)["value"])) + 1.0)
        if (now := self.setting(name)["value"]) != value:
            raise SystemExit(f"{name} is {now!r}, not {value!r}, after it was set: no run")


@contextlib.contextmanager
def restored(server: Server, names: Sequence[str]) -> Iterator[None]:
    """Put each setting of `names` back as it is now when the block exits, however it
    exits: its override set again, else cleared."""
    rows = [server.setting(name) for name in names]
    try:
        yield
    finally:
        for row in rows:
            name, override = row["name"], row["source"] == "override"
            body = (
                {"name": name, "value": row["value"]} if override else {"name": name, "clear": True}
            )
            try:
                server.post("/v1/admin/settings.set", body)
            except httpx.HTTPError as e:
                undo = f"set {name} {json.dumps(row['value'])}" if override else f"reset {name}"
                print(f"{name} was not put back ({e}); run: loom settings {undo}", file=sys.stderr)


def seed(server: Server, namespace: str, docs: Sequence[Mapping[str, Any]]) -> None:
    register_bench_namespace_sync(
        server.post, org=server.org, namespace=namespace, description="assistant cache replay"
    )
    remember_bench_namespace(server.org, namespace)
    for doc in docs:
        out = server.post(
            "/v1/knowledge.upsert", {"org": server.org, "namespace": namespace, **doc}
        )
        if not out.get("chunks_created"):
            raise SystemExit(f"{doc['source_uri']} was stored without a chunk: no run")


def ask(server: Server, namespace: str, question: str) -> dict[str, Any]:
    body = {"org": server.org, "namespace": namespace, "question": question}
    out: dict[str, Any] = server.post("/v1/assistant.ask", body, timeout_s=660.0)
    return out


def ledger_cost(server: Server, namespace: str, answers: int, since: str) -> float:
    """The answers' cost from `cost.summary`, once the ledger holds every one of them."""
    today = datetime.now(UTC).date().isoformat()
    body = {
        "org": server.org,
        "namespace": namespace,
        "operation": "assistant.ask",
        "from_date": since,
        "to_date": today,
    }
    deadline = time.monotonic() + LEDGER_WAIT_S
    while True:
        out = server.post("/v1/cost.summary", body)
        if out["total_ops"] >= answers:
            return float(out["total_cost_usd"])
        if time.monotonic() >= deadline:
            raise SystemExit(f"the ledger holds {out['total_ops']} of {answers} answers: no cost")
        time.sleep(5.0)


def run_arm(
    server: Server, name: str, docs: Sequence[Mapping[str, Any]], questions: Sequence[Question]
) -> Arm:
    namespace = f"bench-cache-{name}-{secrets.token_hex(4)}"
    since = datetime.now(UTC).date().isoformat()
    seed(server, namespace, docs)
    errors = matched = 0
    for question in questions:
        try:
            answer = ask(server, namespace, question.question)
        except httpx.HTTPError as e:
            errors += 1
            print(f"{name} {question.id}: {e}", file=sys.stderr)
            continue
        matched += matches(answer, question)
    answered = len(questions) - errors
    cost = ledger_cost(server, namespace, answered, since) if answered else 0.0
    arm = Arm(name, answered, errors, matched, cost)
    print(
        f"{name}: {arm.answers} answers, {arm.errors} errors, {arm.matches} golden matches, "
        f"${arm.mean_cost:.5f} an answer"
    )
    return arm


def ledger_counts(ledger: Ledger, org: str, namespace: str, answers: int) -> list[Counts]:
    """The counts of each `assistant.ask` row of `namespace`, oldest first, once the ledger
    holds `answers` of them."""
    sql = (
        "SELECT toUInt64OrZero(args['out_cache_read_tokens']) AS cache_read, "
        "toUInt64OrZero(args['out_cache_write_tokens']) AS cache_write, llm_calls "
        f"FROM {ledger.database}.agent_events "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND operation = 'assistant.ask' ORDER BY ts"
    )
    params = {"org": org, "namespace": namespace}
    deadline = time.monotonic() + LEDGER_WAIT_S
    while True:
        rows = ch_rows(ledger.url, ledger.user, ledger.password, sql, params)
        if len(rows) >= answers:
            return [
                Counts(int(row["cache_read"]), int(row["cache_write"]), int(row["llm_calls"]))
                for row in rows
            ]
        if time.monotonic() >= deadline:
            raise SystemExit(f"the ledger holds {len(rows)} of {answers} answers: no pair check")
        time.sleep(5.0)


def run_pair(
    server: Server, docs: Sequence[Mapping[str, Any]], question: Question, ledger: Ledger
) -> tuple[Counts, Counts]:
    """The ledger counts of a greeting and of the question asked after it, with caching on."""
    namespace = f"bench-cache-pair-{secrets.token_hex(4)}"
    seed(server, namespace, docs)
    ask(server, namespace, GREETING)
    ask(server, namespace, question.question)
    greeting, asked, *_ = ledger_counts(ledger, server.org, namespace, 2)
    return greeting, asked


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    ap.add_argument("--token-file", type=Path, help="a file holding an admin token")
    ap.add_argument("--org", required=True)
    ap.add_argument("--min-saving", type=float, default=0.3)
    ap.add_argument("--pair", action="store_true", help="also check that a second answer reads")
    ap.add_argument("--pair-share", type=float, default=0.8)
    ap.add_argument("--ch-url", default=os.environ.get("LOOM_CH_URL", ""))
    ap.add_argument("--ch-user", default=os.environ.get("LOOM_CH_USER", "default"))
    ap.add_argument("--ch-database", default=os.environ.get("LOOM_CH_DATABASE", "loom"))
    args = ap.parse_args(argv)
    if args.pair and not args.ch_url:
        ap.error("--pair reads the ledger through ClickHouse: name it with --ch-url")
    if not DATABASE_RE.match(args.ch_database):
        ap.error(f"--ch-database {args.ch_database!r} is not a database name")
    password = os.environ.get("LOOM_CH_PASSWORD", "")
    ledger = Ledger(args.ch_url, args.ch_user, password, args.ch_database)
    token = args.token_file.read_text().strip() if args.token_file else ""
    docs, questions = load_fixture()
    with httpx.Client() as client:
        server = Server(client, args.url, token, args.org)
        if (provider := server.setting(PROVIDER)["value"]) not in CACHE_MARKER_PROVIDERS:
            print(f"verdict: withheld: {PROVIDER} {provider!r} takes no cache markers")
            return _EXIT["withheld"]
        if args.pair:
            # A read that finds nothing: a refusal exits here, before any answer is paid for.
            ledger_counts(ledger, args.org, "", 0)
        with erase_on_exit_sync(server.post, org=args.org), restored(server, (CACHE, TTL)):
            server.set_in_force(TTL, "5m")
            server.set_in_force(CACHE, False)
            uncached = run_arm(server, "uncached", docs, questions)
            server.set_in_force(CACHE, True)
            cached = run_arm(server, "cached", docs, questions)
            result = verdict(cached, uncached, min_saving=args.min_saving)
            print(f"verdict: {result}")
            if args.pair:
                greeting, asked = run_pair(server, docs, questions[0], ledger)
                paired = pair_verdict(greeting, asked, share=args.pair_share)
                print(
                    f"pair: the greeting cached {greeting.cache_read + greeting.cache_write} "
                    f"tokens in {greeting.model_calls} model turns, the question read "
                    f"{asked.cache_read} in {asked.model_calls}: {paired}"
                )
                result = max(result, paired, key=_SEVERITY.index)
    return _EXIT[result]


if __name__ == "__main__":
    raise SystemExit(main())

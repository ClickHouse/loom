"""Stall the model and embedding providers under a running Loom server and check every
row of the degraded-answer contract.

The harness serves a stub provider on `--port` and drives the server through it. The
server runs with auth off on stores of its own, pointing at the stub (the env is in
docs/benchmarks/running.md):

  POST /v1/chat/completions   the LLM (`LOOM_LLM_PROVIDER=local`)
  POST /v1/embeddings         the embedder (`LOOM_EMBEDDING_PROVIDER=compatible`)
  POST /rerank                a named rerank endpoint (`LOOM_RERANK_ENDPOINTS_JSON`)

The stub sorts each call into a kind: an LLM call by the prompt its system message
carries (`hyde`, `triples`, `synonyms`, `intent`, `judge`, else `other`), an embed as
`query` when every text is one of the rows' queries, else `embed`, and `rerank`. The
current plan says what each kind does: `answer`, `nothing` (the answer that adds
nothing), `stall` (wait until the server hangs up or `--stall-s` passes, then 503) or
`fail` (503 at once). Embeds answer character-trigram vectors; `nothing` answers a vector
opposite to every row. A stall is timed until the server hangs up: that is how long the
server waited on the call, whatever else its request spent.

`run` writes the corpus into a fresh org, then sends each row's requests under its stall
plan and then under its reference plan, one at a time. Every cache the server keeps is
per org and keeps no failure, so a stalled request meets no answer the reference left. A
request the store refuses (503 `BACKEND_UNAVAILABLE`) is resent, at most twice. A row
holds when each of its requests:

- reached the stalled call (the stub saw it);
- waited on no stalled call longer than the row's bound plus `--slack-s`;
- names the row's entry in `degraded` and serves the reference request's list, or
  answers the row's error code, or (a refused op) answers 5xx and wrote nothing.

The bounds are the catalog defaults. The server runs the scalar similarity gates and no
ask recency rerank (docs/benchmarks/running.md says why). `compare` exits 1 when two
runs, one per storage authority, served a different list for any request.

    PYTHONPATH=$PWD .venv/bin/python bench/provider_stall.py run \
        --base-url http://127.0.0.1:7790 --port 17998 --out /tmp/stall-ch.json
    PYTHONPATH=$PWD .venv/bin/python bench/provider_stall.py compare \
        /tmp/stall-ch.json /tmp/stall-pg.json
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import os
import re
import select
import socket
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx

from server.memory.domain.search_prompts import (
    _DERIVED_INTENT_PROMPT,
    _HYDE_PROMPT,
    _ITERATIVE_JUDGE_PROMPT,
    _LLM_TRIPLE_PROMPT,
    _VERB_SYNONYM_PROMPT,
)

LLM_KINDS = (
    ("triples", _LLM_TRIPLE_PROMPT),
    ("synonyms", _VERB_SYNONYM_PROMPT),
    ("intent", _DERIVED_INTENT_PROMPT),
    ("judge", _ITERATIVE_JUDGE_PROMPT),
    ("hyde", _HYDE_PROMPT),
)

# The LLM answers that add nothing: HyDE's bare query, no triples, the verb alone, no
# aggregate, "answered", and an empty synthesis.
NOTHING = {
    "hyde": "",
    "triples": "[]",
    "synonyms": "[]",
    "intent": json.dumps({"op": ""}),
    "judge": json.dumps({"answered": True, "suggested_query": ""}),
    "other": "",
}


def triple_of(query: str) -> str:
    """One triple from the query's words, so the verb-synonym call after it runs."""
    words = re.findall(r"[A-Za-z]+", query)
    verb = words[1] if len(words) > 2 else "is"
    return json.dumps([{"s": words[-1] if words else "?", "v": verb, "o": "?"}])


def trigram_vector(text: str, dim: int) -> list[float]:
    """The character-trigram vector of `text`: texts that share trigrams score high."""
    text = " ".join(text.lower().split()).ljust(3)
    vec = [0.0] * dim
    for i in range(len(text) - 2):
        digest = hashlib.md5(text[i : i + 3].encode()).digest()
        vec[int.from_bytes(digest[:4], "big") % dim] += 1.0
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec]


@dataclass
class Call:
    """One provider call the stub got, and what it did."""

    kind: str
    action: str
    held_s: float | None = None  # a stall: how long the server waited before it hung up

    def __str__(self) -> str:
        return f"{self.kind}:{self.action}"


Reply = tuple[int, dict[str, Any]]


class Stub:
    """The provider stand-in: the plan each call kind follows, and every call it got."""

    def __init__(self, *, dim: int, stall_s: float, queries: set[str]) -> None:
        self.dim = dim
        self.stall_s = stall_s
        self.queries = queries
        self.plan: dict[str, str] = {}
        self.stopping = threading.Event()
        self._calls: list[Call] = []
        self._lock = threading.Lock()

    def act(self, kind: str) -> Call:
        """Log a call of `kind` with what the current plan has it do."""
        with self._lock:
            call = Call(kind, self.plan.get(kind, "answer"))
            self._calls.append(call)
        return call

    def mark(self) -> int:
        with self._lock:
            return len(self._calls)

    def since(self, mark: int) -> list[Call]:
        with self._lock:
            return self._calls[mark:]

    def chat(self, body: dict[str, Any], conn: socket.socket | None = None) -> Reply:
        messages = body.get("messages") or []
        system = " ".join(str(m.get("content")) for m in messages if m.get("role") == "system")
        user = " ".join(str(m.get("content")) for m in messages if m.get("role") == "user")
        call = self.act(next((k for k, prompt in LLM_KINDS if prompt.strip() in system), "other"))
        if failed := self.failure(call, conn):
            return failed
        triples = (call.kind, call.action) == ("triples", "answer")
        text = triple_of(user) if triples else NOTHING[call.kind]
        choice = {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": text},
        }
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        return 200, {"object": "chat.completion", "choices": [choice], "usage": usage}

    def embeddings(self, body: dict[str, Any], conn: socket.socket | None = None) -> Reply:
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        call = self.act("query" if all(t in self.queries for t in texts) else "embed")
        if failed := self.failure(call, conn):
            return failed
        far = [-1.0 / math.sqrt(self.dim)] * self.dim
        vectors = [far if call.action == "nothing" else trigram_vector(t, self.dim) for t in texts]
        data = [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)]
        return 200, {"object": "list", "data": data}

    def rerank(self, body: dict[str, Any], conn: socket.socket | None = None) -> Reply:
        if failed := self.failure(self.act("rerank"), conn):
            return failed
        keep = [
            {"namespace": c["namespace"], "memory_key": c["memory_key"]} for c in body["candidates"]
        ]
        return 200, {"ranked": keep}

    def failure(self, call: Call, conn: socket.socket | None) -> Reply | None:
        """The 503 a stalled or failing call answers, after the stall; None to answer."""
        if call.action not in ("stall", "fail"):
            return None
        if call.action == "stall":
            call.held_s = self.hold(conn)
        return 503, {"error": f"stub {call.action}"}

    def hold(self, conn: socket.socket | None) -> float:
        """Wait until the server hangs up on the call or `stall_s` passes: the seconds the
        server waited on it, whatever else its request was doing."""
        start = time.monotonic()
        while conn is not None and not self.stopping.is_set():
            left = self.stall_s - (time.monotonic() - start)
            if left <= 0:
                break
            readable, _, _ = select.select([conn], [], [], min(left, 0.05))
            try:
                if readable and not conn.recv(1, socket.MSG_PEEK):
                    break  # the server closed the connection: it gave up on the call
            except OSError:
                break
        return round(time.monotonic() - start, 3)

    def serve(self, port: int) -> ThreadingHTTPServer:
        routes = {
            "/v1/chat/completions": self.chat,
            "/v1/embeddings": self.embeddings,
            "/rerank": self.rerank,
        }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
                route = routes.get(self.path)
                status, payload = route(body, self.connection) if route else (404, {})
                out = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:  # the server gave up on the call at its bound
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


# Fictional people and places, one fact a row.
CORPUS = {
    "people/maria/sister": "Maria Okafor has a sister named Lena who lives in Brightwater.",
    "people/maria/brother": "Maria Okafor's brother Tomas runs the Harbor Bakery.",
    "people/maria/job": "Maria Okafor works as a ferry pilot on the Vellmar crossing.",
    "people/lena/job": "Lena Okafor teaches violin at the Brightwater conservatory.",
    "people/tomas/bread": "Tomas Okafor bakes rye bread every morning at five.",
    "people/omar/dog": "Omar Reyes adopted a dog called Biscuit from the shelter.",
    "people/omar/cat": "Omar Reyes keeps a cat named Juniper.",
    "people/omar/children": "Omar Reyes has a son named Ilan and a daughter named Mira.",
    "people/ilan/chess": "Ilan Reyes plays chess at the Vellmar club on Tuesdays.",
    "people/mira/school": "Mira Reyes studies marine biology at Kestrel College.",
    "people/priya/job": "Priya Nair works at the Lantern Library as an archivist.",
    "people/priya/trip-spring": "Priya Nair visited Kestrel Island in the spring.",
    "people/priya/trip-autumn": "Priya Nair visited Kestrel Island again in the autumn.",
    "people/priya/parents": "Priya Nair's parents run a tea shop in Old Quarry.",
    "people/jonas/job": "Jonas Weller repairs bicycles at the Copper Wheel shop.",
    "people/jonas/marathon": "Jonas Weller ran the Vellmar marathon twice.",
    "people/jonas/mother": "Jonas Weller's mother paints watercolors of the harbor.",
    "people/jonas/father": "Jonas Weller's father restores old clocks.",
    "places/bakery/buns": "The Harbor Bakery sells cardamom buns on Fridays.",
    "places/library/hours": "The Lantern Library opens at nine on weekdays.",
    "places/copper-wheel/owner": "The Copper Wheel shop belongs to Edda Brandt.",
    "places/kestrel/ferry": "The ferry to Kestrel Island leaves from pier four.",
    "places/old-quarry/market": "Old Quarry holds a night market every Saturday.",
    "people/edda/hobby": "Edda Brandt collects antique maps of the coast.",
}
WARM_UP = "Which shop belongs to Edda Brandt?"
SEARCH = "memory.search"
ASK = "memory.ask"
SET = "memory.set"


@dataclass
class Row:
    """One contract row: a provider call that stalls past its bound or fails, and what the
    op's answer must be."""

    name: str
    op: str
    stalled: str  # the call kind the stall plan stalls or fails
    queries: list[str]
    stall: dict[str, str]
    reference: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    reference_params: dict[str, Any] | None = None  # None: the stalled request's params
    bound_s: float = 0.0  # the longest the server may wait on one stalled call
    degraded: str = ""  # the entry the answer names in `degraded`
    error_code: str = ""  # the code the op answers instead of a list
    refused: bool = False  # the op cannot answer at all: 5xx, nothing written

    @property
    def compared(self) -> bool:
        """Whether the row checks the served list against a reference request."""
        return not (self.error_code or self.refused)


def contract() -> list[Row]:
    """Every row of the degraded-answer contract, with main's bounds. Each row keeps its
    own query texts and side texts: the server caches per org and text, and a row must
    not meet an answer another row left."""
    llm = [kind for kind, _ in LLM_KINDS] + ["other"]
    graph = {"search_mode": "graph"}
    return [
        Row(
            "hyde",
            SEARCH,
            "hyde",
            [
                "Where does Lena Okafor teach?",
                "What does Jonas Weller repair?",
                "Who keeps Biscuit?",
            ],
            {"hyde": "stall"},
            params={"hyde": True},
            reference_params={"hyde": False},
            bound_s=6.0,  # memory_search_hyde_timeout_s
            degraded="memory.search: hyde_dropped",
        ),
        Row(
            "triples",
            SEARCH,
            "triples",
            [
                "Who runs the Harbor Bakery?",
                "Who keeps a cat named Juniper?",
                "Who paints watercolors?",
            ],
            {"triples": "stall"},
            {"triples": "nothing"},
            params=graph,
            bound_s=3.0,  # extract_query_triples_llm
            degraded="llm: query_entities_dropped",
        ),
        Row(
            "verb_synonyms",
            SEARCH,
            "synonyms",
            [
                "Who teaches violin in Brightwater?",
                "Who repairs bicycles in Vellmar?",
                "Who restores old clocks?",
            ],
            {"synonyms": "stall"},
            {"synonyms": "nothing"},
            params=graph,
            bound_s=3.0,  # expand_verb_synonyms
            degraded="llm: verb_synonyms_dropped",
        ),
        # Count questions the deterministic parser cannot map.
        Row(
            "intent",
            SEARCH,
            "intent",
            [
                "How many marathons did Jonas Weller run?",
                "How many bicycles has Jonas Weller repaired?",
                "How many trips did Priya Nair take to Kestrel Island?",
            ],
            {"intent": "stall"},
            {"intent": "nothing"},
            bound_s=6.0,  # extract_derived_intent_llm
            degraded="llm: derived_intent_dropped",
        ),
        # Top similarities inside the judge's band. The judge runs only while the search's
        # wall budget affords its round, so a host slow enough to spend it leaves it unreached.
        Row(
            "judge",
            SEARCH,
            "judge",
            [
                "What does Edda Brandt collect?",
                "What does the Harbor Bakery sell?",
                "Who owns the Copper Wheel shop?",
            ],
            {"judge": "stall"},
            {"judge": "nothing"},
            params={"recipe": "quality"},
            bound_s=6.0,  # judge_results_iteratively
            degraded="llm: judge_skipped",
        ),
        # HyDE spends the wait, and the budget then refuses the judge.
        Row(
            "every_llm_call",
            SEARCH,
            "hyde",
            [
                "What does Mira Reyes study?",
                "When does the Lantern Library open?",
                "What does Ilan Reyes play?",
            ],
            dict.fromkeys(llm, "stall"),
            dict.fromkeys(llm, "nothing"),
            params={"recipe": "quality"},
            bound_s=6.0,
            degraded="memory.search: hyde_dropped",
        ),
        # Set questions: each instance phrase is a side embed, two tries.
        Row(
            "side_embeds",
            SEARCH,
            "embed",
            [
                "What pets does Omar Reyes have?",
                "Who are Maria Okafor's siblings?",
                "Who are Jonas Weller's parents?",
            ],
            {"embed": "stall"},
            {"embed": "nothing"},
            bound_s=2.5,  # memory_search_embed_bound_s
            degraded="embedder: sub_query_dropped",
        ),
        # The reference reranker keeps the input order.
        Row(
            "rerank",
            SEARCH,
            "rerank",
            [
                "Where does Priya Nair work?",
                "What does Tomas Okafor bake?",
                "Where does the Kestrel ferry leave from?",
            ],
            {"rerank": "stall"},
            params={"rerank": "stub"},
            bound_s=8.0,  # memory_search_rerank_timeout_s
            degraded="rerank: input_order_kept",
        ),
        Row(
            "query_embed",
            SEARCH,
            "query",
            ["Which pier does the ferry to Kestrel Island use?"],
            {"query": "stall"},
            bound_s=2.5,
            error_code="EMBED_TIMEOUT",
        ),
        Row(
            "ask_triples",
            ASK,
            "triples",
            ["Who bakes rye bread?", "Who studies marine biology?"],
            {"triples": "stall"},
            {"triples": "nothing"},
            params=graph,
            bound_s=3.0,
            degraded="llm: query_entities_dropped",
        ),
        Row(
            "ask_side_embeds",
            ASK,
            "embed",
            ["Which children does Omar Reyes have?", "Who are Mira Reyes's grandparents?"],
            {"embed": "stall"},
            {"embed": "nothing"},
            bound_s=2.5,
            degraded="embedder: sub_query_dropped",
        ),
        # The knowledge read starts first and embeds the same question with no bound of its
        # own; the memory search's two 2.5 s tries both wait on that one call.
        Row(
            "ask_query_embed",
            ASK,
            "query",
            ["Which day does Old Quarry hold its night market?"],
            {"query": "stall"},
            bound_s=5.0,
            error_code="EMBED_TIMEOUT",
        ),
        # The synthesis call has no bound below the LLM client's request timeout: it
        # fails at once, four tries.
        Row(
            "ask_synthesis_fail",
            ASK,
            "other",
            ["Which club does Ilan Reyes play chess at?"],
            {"other": "fail"},
            refused=True,
        ),
        # Three tries; a stalled one waits http_client_timeout_s.
        Row(
            "set_embed_fail",
            SET,
            "embed",
            ["Edda Brandt sails a small boat called Tern."],
            {"embed": "fail"},
            refused=True,
        ),
        Row(
            "set_embed_stall",
            SET,
            "embed",
            ["Ilan Reyes keeps a notebook of chess openings."],
            {"embed": "stall"},
            bound_s=20.0,
            refused=True,
        ),
    ]


@dataclass
class Answer:
    """What one request got, and the stub calls made while it ran."""

    query: str
    status: int
    elapsed_s: float
    calls: list[str]  # `kind:action`, in order
    held_s: list[float] = field(default_factory=list)  # each stalled call's wait
    degraded: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    error_code: str = ""
    written: bool = False  # a set: whether its key reads back afterwards


def check_row(
    row: Row, stalled: list[Answer], reference: list[Answer], slack_s: float
) -> list[str]:
    """Why `row` does not hold on these answers; empty when it does."""
    problems: list[str] = []
    by_query = {a.query: a for a in reference}
    for a in stalled:
        q = repr(a.query)
        if f"{row.stalled}:{row.stall[row.stalled]}" not in a.calls:
            problems.append(f"{q} never reached the {row.stalled} call")
            continue
        if a.held_s and max(a.held_s) > row.bound_s + slack_s:
            problems.append(f"{q} waited {max(a.held_s):.2f}s on a call, bound {row.bound_s}s")
        if row.refused:
            if a.status < 500 or a.written:
                problems.append(f"{q} answered {a.status}, written: {a.written}")
        elif row.error_code:
            if a.error_code != row.error_code:
                problems.append(f"{q} answered {a.status} {a.error_code!r}, not {row.error_code}")
        elif a.status != 200:
            problems.append(f"{q} answered {a.status} {a.error_code!r}")
        else:
            if not any(d == row.degraded or d.startswith(f"{row.degraded} (") for d in a.degraded):
                problems.append(f"{q} names no {row.degraded!r} in degraded {a.degraded}")
            ref = by_query.get(a.query)
            if ref is None or ref.status != 200:
                problems.append(f"{q} has no reference answer")
            elif a.keys != ref.keys:
                problems.append(f"{q} served {a.keys}, the reference {ref.keys}")
    return problems


def error_code(payload: Any) -> str:
    """The code of an error answer (`{"detail": {"code": ...}}`); "" for any other."""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return str(detail.get("code") or "") if isinstance(detail, dict) else ""


class Driver:
    """Sends requests to the server one at a time and records what the stub saw."""

    def __init__(self, stub: Stub, base_url: str, org: str, namespace: str) -> None:
        self.stub = stub
        self.base_url = base_url.rstrip("/")
        self.org = org
        self.namespace = namespace
        self.http = httpx.Client(timeout=300.0)

    def post(self, op: str, body: dict[str, Any]) -> tuple[httpx.Response, float]:
        body = {"org": self.org, "namespace": self.namespace, **body}
        while True:
            start = time.monotonic()
            r = self.http.post(f"{self.base_url}/v1/{op}", json=body)
            elapsed = time.monotonic() - start
            if r.status_code != 429:  # a rate limit is not an answer: wait as told, resend
                return r, elapsed
            time.sleep(float(r.headers.get("retry-after") or 1))

    def scalar_gates(self) -> bool:
        """Whether the server serves the scalar similarity gates. Gates calibrated on the
        stub's vectors mark distinct corpus facts as duplicates, and a calibration probe is
        an embed that a row could stall."""
        health = self.http.get(f"{self.base_url}/v1/health").json()
        adaptive = health.get("adaptive_thresholds") or {}
        return bool(adaptive.get("ready")) and not adaptive.get("calibration_hash")

    def seed(self) -> None:
        """The corpus, then one search and one ask, so no row pays for a cold path."""
        for key, value in CORPUS.items():
            r, _ = self.post(SET, {"memory_key": key, "value": value, "memory_type": "semantic"})
            r.raise_for_status()
        for op in (SEARCH, ASK):
            r, _ = self.post(op, request(op, WARM_UP, {}))
            r.raise_for_status()

    def settled(self, mark: int) -> list[Call]:
        """The calls since `mark`, once every stalled one has seen the server hang up."""
        deadline = time.monotonic() + self.stub.stall_s + 1
        while True:
            calls = self.stub.since(mark)
            held = all(c.held_s is not None for c in calls if c.action == "stall")
            if held or time.monotonic() > deadline:
                return calls
            time.sleep(0.02)

    def send(self, op: str, query: str, params: dict[str, Any], plan: dict[str, str]) -> Answer:
        """`send_once`, resent at most twice while the answer is 503 `BACKEND_UNAVAILABLE`:
        the store refused the request, so it says nothing about the provider."""
        for _ in range(2):
            answer = self.send_once(op, query, params, plan)
            if answer.error_code != "BACKEND_UNAVAILABLE":
                return answer
            print(f"    {query!r} answered BACKEND_UNAVAILABLE, resent", flush=True)
        return self.send_once(op, query, params, plan)

    def send_once(
        self, op: str, query: str, params: dict[str, Any], plan: dict[str, str]
    ) -> Answer:
        self.stub.plan = plan
        mark = self.stub.mark()
        r, elapsed = self.post(op, request(op, query, params))
        self.stub.plan = {}
        calls = self.settled(mark)
        try:
            payload = r.json()
        except ValueError:
            payload = {}
        answer = Answer(
            query=query,
            status=r.status_code,
            elapsed_s=round(elapsed, 3),
            calls=[str(c) for c in calls],
            held_s=[c.held_s for c in calls if c.held_s is not None],
            degraded=list(payload.get("degraded") or []),
            keys=[str(h.get("memory_key", "")) for h in payload.get("results") or []],
            error_code=error_code(payload),
        )
        if op == SET:
            got, _ = self.post("memory.get", {"memory_key": set_key(query)})
            answer.written = bool(got.json().get("found"))
        return answer

    def run_row(self, row: Row) -> tuple[list[Answer], list[Answer]]:
        """The row's requests under its stall plan, then under its reference plan."""
        stalled = [self.send(row.op, q, row.params, row.stall) for q in row.queries]
        reference: list[Answer] = []
        if row.compared:
            params = row.params if row.reference_params is None else row.reference_params
            reference = [self.send(row.op, q, params, row.reference) for q in row.queries]
        return stalled, reference


def set_key(value: str) -> str:
    return "stall/" + hashlib.sha1(value.encode()).hexdigest()[:12]


def request(op: str, query: str, params: dict[str, Any]) -> dict[str, Any]:
    """The body of a row's request: no search moves a later one."""
    if op == SET:
        return {"memory_key": set_key(query), "value": query, "memory_type": "semantic", **params}
    body: dict[str, Any] = {"query": query, "top_k": 10, "namespace_scope": "this"}
    if op == ASK:
        return body | {"reinforce": False, "reinforcement_weight": 0, **params}
    return body | {"reinforcement_weight": 0, "auto_touch": False, **params}


def run(args: argparse.Namespace) -> int:
    rows = [r for r in contract() if not args.rows or r.name in args.rows]
    queries = {q for r in rows if r.op != SET for q in r.queries} | {WARM_UP}
    stub = Stub(dim=args.dim, stall_s=args.stall_s, queries=queries)
    server = stub.serve(args.port)
    org = f"stall-{uuid.uuid4().hex[:8]}"
    driver = Driver(stub, args.base_url, org, args.namespace)
    report: dict[str, Any] = {"org": org, "rows": {}}
    failed = 0
    try:
        if not driver.scalar_gates():
            print("start the server with LOOM_ADAPTIVE_THRESHOLDS=false", file=sys.stderr)
            return 1
        driver.seed()
        for row in rows:
            stalled, reference = driver.run_row(row)
            problems = check_row(row, stalled, reference, args.slack_s)
            failed += bool(problems)
            held = max((s for a in stalled for s in a.held_s), default=0.0)
            slowest = max(a.elapsed_s for a in stalled)
            print(
                f"{row.name:19} {'FAIL' if problems else 'ok':4} {len(stalled)} requests, "
                f"longest wait on a call {held:.2f}s (bound {row.bound_s}s), "
                f"slowest answer {slowest:.2f}s",
                flush=True,
            )
            for p in problems:
                print(f"    {p}", flush=True)
            report["rows"][row.name] = {
                "problems": problems,
                "stalled": [dataclasses.asdict(a) for a in stalled],
                "reference": [dataclasses.asdict(a) for a in reference],
            }
    finally:
        stub.stopping.set()
        server.shutdown()
    if args.out:
        with open(args.out, "w") as f:
            json.dump(report, f, indent=1)
    print(f"{len(rows) - failed} of {len(rows)} rows hold (org {org})")
    return 1 if failed else 0


def compare(args: argparse.Namespace) -> int:
    """Exit 1 when two runs served a different list for any request of a row both ran."""
    with open(args.a) as f:
        a = json.load(f)["rows"]
    with open(args.b) as f:
        b = json.load(f)["rows"]
    same = differ = 0
    for name in sorted(a.keys() & b.keys()):
        for arm in ("stalled", "reference"):
            right = {x["query"]: x["keys"] for x in b[name][arm]}
            for x in a[name][arm]:
                if x["query"] not in right:
                    continue
                if x["keys"] == right[x["query"]]:
                    same += 1
                else:
                    differ += 1
                    print(f"{name} {arm} {x['query']!r}: {x['keys']} vs {right[x['query']]}")
    print(f"{same} lists identical, {differ} differ")
    return 1 if differ or not same else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="serve the stub and check every contract row")
    r.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    r.add_argument("--port", type=int, default=17998, help="the stub's port")
    r.add_argument("--dim", type=int, default=1024, help="the server's LOOM_EMBEDDING_DIM")
    r.add_argument("--namespace", default="provider-stall")
    r.add_argument("--stall-s", type=float, default=30.0, help="how long a stalled call waits")
    r.add_argument("--slack-s", type=float, default=1.0, help="what a wait may add to its bound")
    names = [row.name for row in contract()]
    r.add_argument("--rows", nargs="*", default=[], choices=names, help="only these rows")
    r.add_argument("--out", default="", help="write every answer here, for compare")
    c = sub.add_parser("compare", help="exit 1 when two runs served different lists")
    c.add_argument("a")
    c.add_argument("b")
    args = p.parse_args(argv)
    return run(args) if args.cmd == "run" else compare(args)


if __name__ == "__main__":
    sys.exit(main())

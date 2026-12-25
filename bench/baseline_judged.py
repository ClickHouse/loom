"""The parity replay's judged phase: a judge model grades both systems' pooled results, a
seeded sample of the graded documents goes to people, and Loom's graded measures are
compared with the baseline's per class through the bench gate.

`bench/baseline_replay.py --judge` runs it after the coverage and retrieval phases, only
on request: it spends one judge call per pooled document, two per compared query.

1. Pool. Per measured query, the union of the baseline's first k documents and Loom's,
   keyed by upstream link. A document Loom holds no text of for the query's principal at
   the query's time (an unmapped baseline document, one Loom lacks) is unjudged: counted
   per system and never graded as irrelevant, which would reward the system that missed
   it for the other's broken link.
2. Grade. The judge grades each pooled document's text, read with `knowledge.get` under
   the query's principal's token at the query's time, 0, 1 or 2 against the query, at
   temperature 0 and in sorted (query, link) order. Every grade goes to `--judged-out`
   with the judge's fingerprint; `--from-judged` reads them back instead of calling it.
3. Audit. `--human-audit-share` of the pooled documents with text, drawn with `--seed`
   over the sorted pool, go to `--human-audit-out` without the judge's grades, so people
   grade them blind; `--human-audit-labels` reads their grades back, and the report gives
   the judge's exact and binary agreement with them with Wilson lower bounds.
4. Measures and gates. Per query and system, nDCG@k with the grade as the gain and
   recall@k over the documents graded above 0, unjudged documents left out of the
   ranking. A judge error breaks its query in both systems; a query with nothing graded
   above 0 has no measure. Per class and measure, Loom is compared with the baseline by
   `_gate.paired_score_gate`, whose verdict reads advisory unless people labelled every
   drawn document and a trust snapshot of the judge's fingerprint passes.
5. Pairwise (`--pairwise`). The judge compares each query's two result lists twice, each
   shown first once and both cut to one length; a verdict that changes with the order is
   a tie, and a judge error is broken, never a tie.

The judged and audit files hold query text and are written readable by their owner alone.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

try:
    from loom.parity import replay
except ModuleNotFoundError:  # a checkout without the SDK installed
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
    from loom.parity import replay
from loom._files import write_atomic
from loom.parity.measures import mean, rounded
from loom.parity.recording import RecordedQuery
from loom.parity.thresholds import CLASSES
from loom.transport import Transport, checked_base_url

from bench import _gate, judges
from bench.beir_knowledge import graded_ndcg, graded_recall
from bench.judge_configs import fingerprint_of
from bench.knowledge_retrieval import require_real_embedder
from bench.quality import run_metadata
from server.tracker.domain.test_signal import wilson_lower

RELEVANCE_SYSTEM = (
    "Grade how well the document answers the search query. Reply with JSON "
    '{"grade": 0|1|2}: 2 answers it, 1 is on topic but partial, 0 does not help.'
)
PAIRWISE_SYSTEM = (
    "Two result lists answer one search query. Reply with JSON "
    '{"better": "1"|"2"|"tie"} naming the list that answers it better.'
)
JUDGE_MAX_TOKENS = 20
# Characters of a document's text the judge reads, from its start.
JUDGE_DOC_CHARS = 6_000
# Characters of a result list the order-swapped comparison shows, both lists cut to one.
ANSWER_CHARS = 4_000
_GRADES = (0, 1, 2)
_BETTER = ("1", "2", "tie")
# A reply's first JSON object, for a model the provider cannot hold to JSON-object mode.
_JSON_OBJECT = re.compile(r"\{[^{}]*\}")
# The two presentation orders of a comparison, as the judged file names them.
ORDERS = ("baseline_first", "loom_first")
AUDIT_ID_CHARS = 16
# A labeler is a pseudonymous key, never a name.
LABELER_MAX_CHARS = 128
FINGERPRINT_NAME = "baseline_judged"
REFUSED_GATE = (
    "the judged pool's grades are a model's; label the human audit sample ({labelled} of "
    "{drawn} labelled) before --gate"
)

Better = Literal["1", "2", "tie"]
Outcome = Literal["baseline", "loom", "tie"]
# (query id, link) -> the judge's grade, None for a judge error.
Grades = dict[tuple[str, str], int | None]
# (query id, order) -> the list the judge preferred in that order, None for a judge error.
Orders = dict[tuple[str, str], Better | None]


@dataclass(frozen=True, slots=True)
class PoolItem:
    query_id: str
    # The upstream link, the item's key; a Loom address stands in for a document with none.
    link: str
    # The Loom address whose text is judged, and the namespace it is read in; None for an
    # unjudged document.
    address: str | None
    namespace: str
    # 1-based rank in each system's first k; None when the system did not rank it.
    in_baseline: int | None
    in_loom: int | None


@dataclass(frozen=True, slots=True)
class AuditItem:
    audit_id: str
    query_id: str
    link: str
    address: str


@dataclass(slots=True)
class _Entry:
    link: str
    address: str | None
    namespace: str
    in_baseline: int | None = None
    in_loom: int | None = None


def pool(query_id: str, ranked: replay.Ranked) -> list[PoolItem]:
    """The union of both systems' first k, the baseline's in its order and then Loom's
    other hits. A Loom hit joins a baseline document of its link or its address; a
    baseline document gets text only when Loom holds it for the query's principal or a
    Loom hit names it."""
    entries: list[_Entry] = []
    keyed: dict[str, _Entry] = {}

    def add(entry: _Entry, *keys: str) -> None:
        entries.append(entry)
        for key in keys:
            if key:
                keyed.setdefault(key, entry)

    for rank, hit in enumerate(ranked.baseline, 1):
        held = hit.state == "present"
        link = hit.link or hit.address or f"rank:{rank}"
        entry = _Entry(link, hit.address if held else None, hit.namespace if held else "", rank)
        add(entry, hit.link, hit.address)
    for rank, hit in enumerate(ranked.loom, 1):
        joined = keyed.get(hit.link) if hit.link else None
        joined = joined or keyed.get(hit.address)
        if joined is None:
            entry = _Entry(hit.link or hit.address, hit.address, hit.namespace, in_loom=rank)
            add(entry, hit.link, hit.address)
        elif joined.in_loom is None:  # a second hit of one link is the same document
            joined.in_loom = rank
            if joined.address is None:
                joined.address, joined.namespace = hit.address, hit.namespace
    return [
        PoolItem(query_id, e.link, e.address, e.namespace, e.in_baseline, e.in_loom)
        for e in entries
    ]


def _reply(text: str) -> dict[str, Any]:
    """The judge's reply as a JSON object: the whole text, else its first object; {}."""
    for candidate in (text, *_JSON_OBJECT.findall(text)):
        with contextlib.suppress(ValueError):
            if isinstance(parsed := json.loads(candidate), dict):
                return parsed
    return {}


async def grade_one(
    client: httpx.AsyncClient, model: str, query: str, doc: str
) -> tuple[int | None, str]:
    """The judge's grade of the document for the query and ''; None and why for a failed
    call or a reply that is not a grade."""
    prompt = f"Search query: {query}\n\nDocument:\n{doc}"
    try:
        reply, _ = await judges.achat(
            client,
            model,
            prompt,
            max_tokens=JUDGE_MAX_TOKENS,
            system=RELEVANCE_SYSTEM,
            json_object=True,
        )
    except (httpx.HTTPError, ValueError) as e:
        return None, f"call_failed: {type(e).__name__}"
    grade = _reply(reply).get("grade")
    return (grade, "") if type(grade) is int and grade in _GRADES else (None, "unparsed")


def _cut(text: str, n: int) -> str:
    """`text` cut at its last whitespace at or before `n` characters (at `n` without one)."""
    if len(text) <= n:
        return text
    at = max(text.rfind(c, 0, n + 1) for c in " \n\t")
    return text[:at] if at > 0 else text[:n]


def render(links: Sequence[str], texts: Mapping[str, str]) -> str:
    """A result list as the judge reads it: each document's opening text in rank order,
    numbered, each cut to its share of ANSWER_CHARS."""
    share = ANSWER_CHARS // max(len(links), 1)
    return "\n\n".join(f"{n}. {_cut(texts[link], share)}" for n, link in enumerate(links, 1))


def length_matched(a: str, b: str) -> tuple[str, str]:
    """Both lists cut to the shorter one's length, at most ANSWER_CHARS: the judge reads
    two lists of one length, and neither is padded."""
    n = min(len(a), len(b), ANSWER_CHARS)
    return a[:n], b[:n]


async def compare_once(
    client: httpx.AsyncClient, model: str, query: str, first: str, second: str
) -> Better | None:
    """The list the judge prefers, as shown ("1" the first), or "tie"; None for a failed
    call or a reply that names neither."""
    prompt = f"Search query: {query}\n\nList 1:\n{first}\n\nList 2:\n{second}"
    try:
        reply, _ = await judges.achat(
            client,
            model,
            prompt,
            max_tokens=JUDGE_MAX_TOKENS,
            system=PAIRWISE_SYSTEM,
            json_object=True,
        )
    except (httpx.HTTPError, ValueError):
        return None
    better = str(_reply(reply).get("better")).lower()
    return better if better in _BETTER else None


async def compare(
    client: httpx.AsyncClient, model: str, query: str, base: str, loom: str
) -> tuple[Better | None, Better | None]:
    """The judge's preference with the baseline's list shown first, then with Loom's."""
    a, b = length_matched(base, loom)
    return (
        await compare_once(client, model, query, a, b),
        await compare_once(client, model, query, b, a),
    )


def outcome(baseline_first: Better | None, loom_first: Better | None) -> Outcome | None:
    """The comparison's winner: the list preferred in both orders, else a tie (a tie in
    either order, or a preference that follows the position); None for a judge error."""
    if baseline_first is None or loom_first is None:
        return None
    if (baseline_first, loom_first) == ("1", "2"):
        return "baseline"
    if (baseline_first, loom_first) == ("2", "1"):
        return "loom"
    return "tie"


def consistent(baseline_first: Better, loom_first: Better) -> bool:
    """Whether the two orders tell the same verdict."""
    return (baseline_first, loom_first) in {("1", "2"), ("2", "1"), ("tie", "tie")}


def _aid(seed: int, item: PoolItem) -> str:
    key = f"{seed}\0{item.query_id}\0{item.link}"
    return hashlib.sha256(key.encode()).hexdigest()[:AUDIT_ID_CHARS]


def draw_audit(items: Sequence[PoolItem], share: float, seed: int) -> list[AuditItem]:
    """`share` of the pooled documents with text, drawn with `seed` over the pool sorted
    by (query, link), so the draw never depends on an iteration order; by audit id."""
    graded = sorted((i for i in items if i.address), key=lambda i: (i.query_id, i.link))
    n = math.ceil(round(share * len(graded), 6))  # 0.7 * 10 is 7.000000000000001
    picked = random.Random(seed).sample(graded, n)
    return sorted(
        (AuditItem(_aid(seed, i), i.query_id, i.link, i.address or "") for i in picked),
        key=lambda a: a.audit_id,
    )


def _jsonl(path: Path, flag: str) -> list[dict[str, Any]]:
    """The file's JSON object lines; `InputError` naming the flag and the line otherwise."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise replay.InputError(f"{flag} {path}: {e.strerror or type(e).__name__}") from e
    rows = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            raise replay.InputError(f"{flag} {path} line {n}: not a JSON object")
        rows.append(row)
    return rows


def read_labels(path: Path, drawn: Mapping[str, AuditItem]) -> dict[str, int]:
    """People's grade of each drawn document, the majority of its labels; a tie leaves the
    document unlabelled."""
    votes: defaultdict[str, Counter[int]] = defaultdict(Counter)
    for n, row in enumerate(_jsonl(path, "--human-audit-labels"), 1):
        aid, grade, labeler = row.get("audit_id"), row.get("grade"), row.get("labeler")
        well_formed = (
            isinstance(aid, str)
            and type(grade) is int
            and grade in _GRADES
            and isinstance(labeler, str)
            and 0 < len(labeler) <= LABELER_MAX_CHARS
        )
        if not well_formed:
            raise replay.InputError(
                f"--human-audit-labels {path} label {n}: a label is "
                f"{{audit_id, grade 0, 1 or 2, labeler of 1-{LABELER_MAX_CHARS} characters}}"
            )
        if aid not in drawn:
            raise replay.InputError(f"labels file names {aid}, which this seed did not draw")
        votes[aid][grade] += 1
    labels = {}
    for aid, counted in votes.items():
        (grade, top), *rest = counted.most_common()
        if not rest or rest[0][1] < top:
            labels[aid] = grade
    return labels


def agreement(scope: str, pairs: Sequence[tuple[int, int]]) -> dict[str, Any]:
    """The judge's agreement with people over (judge, person) grades: exact, and on
    whether a document helps at all (grade above 0), each with its Wilson lower bound,
    and the count of each grade pair."""
    n = len(pairs)
    exact = sum(j == p for j, p in pairs)
    binary = sum((j > 0) == (p > 0) for j, p in pairs)
    return {
        "scope": scope,
        "labelled": n,
        "exact": rounded(exact / n) if n else None,
        "exact_lower": round(wilson_lower(exact, n), 4),
        "binary": rounded(binary / n) if n else None,
        "binary_lower": round(wilson_lower(binary, n), 4),
        "confusion": dict(sorted(Counter(f"{j}/{p}" for j, p in pairs).items())),
    }


def _write_private(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    """JSON lines readable by their owner alone, as the report is: they hold query text."""
    text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    write_atomic(path, text.encode(), mode=0o600)


async def _health(base_url: str) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/v1/health"
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(url, timeout=30)
    except httpx.HTTPError as e:
        raise SystemExit(
            f"parity: {url} was not answered ({type(e).__name__}): no judged run"
        ) from e
    if r.status_code != 200:
        raise SystemExit(f"parity: {url} answered {r.status_code}: no judged run")
    health: dict[str, Any] = r.json()
    return health


def instrument(args: argparse.Namespace, base_url: str) -> dict[str, Any]:
    """The server's embedder and build, which the report records, once neither it nor the
    judge is a stand-in: `SystemExit` with the line otherwise, before any query or judge
    call."""
    measured = run_metadata(asyncio.run(_health(base_url)))
    require_real_embedder(measured)
    if args.judge_model or not args.from_judged:
        judges.require_real_judge(args.judge_model or "")
    return measured


def judge_client() -> httpx.AsyncClient:
    """The client judge calls go through, apart from Loom's: it never carries a Loom token."""
    return httpx.AsyncClient()


async def _gathered[T](work: Sequence[Coroutine[Any, Any, T]]) -> list[T]:
    """Each coroutine's result, in order; the first failure cancels the rest and is raised,
    so no request outlives the clients it was sent through."""
    tasks = [asyncio.ensure_future(w) for w in work]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class _Texts:
    """The text of each pooled document Loom holds, read under its query's principal's
    token at the query's time, once per token, namespace, address and time."""

    def __init__(self, replayed: replay.Replayed, stack: contextlib.AsyncExitStack) -> None:
        self.replayed = replayed
        self.stack = stack
        self.server = checked_base_url(replayed.server)  # the replay checked it
        inputs = replayed.result.inputs
        key = f"{inputs['recording_sha256']}|{inputs['map_sha256']}|judged"
        self.digest = hashlib.sha256(key.encode()).hexdigest()
        self.transports: dict[str, Transport] = {}
        self.limit = asyncio.Semaphore(replay.IN_FLIGHT)

    def transport(self, label: str) -> Transport:
        r = self.replayed
        token = replay.token_for(label, r.tokens, r.default_token)
        if token not in self.transports:
            self.transports[token] = Transport(self.server, token, consumer=replay.CONSUMER)
            self.stack.push_async_callback(self.transports[token].close)
        return self.transports[token]

    async def read(
        self, label: str, namespace: str, address: str, as_of: str, query_id: str
    ) -> str:
        """The text's first JUDGE_DOC_CHARS characters; '' when Loom holds none. A read at a
        past time answers the whole text: it takes no `chars`, so it has no next page."""
        body = {"namespace": namespace, "source_uri": address, "known_as_of": as_of}
        key = f"{namespace}|{address}|{as_of}"
        rid = replay.request_id(self.digest, "judged-get", label, key)
        async with self.limit:
            transport = self.transport(label)
            answer, _ = await replay.call(transport, label, "knowledge.get", body, rid, query_id)
        if not answer or answer.get("found") is not True:
            return ""
        return str(answer.get("content") or "")[:JUDGE_DOC_CHARS]


async def read_texts(
    replayed: replay.Replayed, queries: Sequence[RecordedQuery], pools: Mapping[str, list[PoolItem]]
) -> dict[tuple[str, str], str]:
    """(query id, link) -> the text the judge reads, for each pooled document Loom holds."""
    options = replayed.result.options
    wanted: dict[tuple[str, str, str, str], list[tuple[str, str]]] = defaultdict(list)
    for q in queries:
        for item in pools[q.query_id]:
            if item.address:
                key = (
                    replay.label_of(q),
                    item.namespace,
                    item.address,
                    replay.known_as_of(q, options),
                )
                wanted[key].append((q.query_id, item.link))
    keys = sorted(wanted)
    async with contextlib.AsyncExitStack() as stack:
        texts = _Texts(replayed, stack)
        read = await _gathered([texts.read(*k, wanted[k][0][0]) for k in keys])
    return {item: text for k, text in zip(keys, read, strict=True) if text for item in wanted[k]}


@dataclass(frozen=True, slots=True)
class _Judged:
    fingerprint: str
    grades: Grades
    orders: Orders


def _sides(items: Sequence[PoolItem], judged: Iterable[str]) -> tuple[list[str], list[str]]:
    """The links of each system's first k that were judged, in its rank order."""
    kept = set(judged)
    base = sorted(
        (i for i in items if i.in_baseline and i.link in kept), key=lambda i: i.in_baseline or 0
    )
    loom = sorted((i for i in items if i.in_loom and i.link in kept), key=lambda i: i.in_loom or 0)
    return [i.link for i in base], [i.link for i in loom]


async def judge(
    args: argparse.Namespace,
    replayed: replay.Replayed,
    queries: Sequence[RecordedQuery],
    pools: Mapping[str, list[PoolItem]],
) -> _Judged:
    """Grade every pooled document with text and, with `--pairwise`, compare each query's
    lists in both orders; every judgement goes to `--judged-out`."""
    model = args.judge_model
    fp = fingerprint_of(FINGERPRINT_NAME, models=(model,))
    texts = await read_texts(replayed, queries, pools)
    limit = asyncio.Semaphore(args.judge_workers)
    by_id = {q.query_id: q for q in queries}
    async with judge_client() as client:

        async def graded(qid: str, link: str) -> tuple[int | None, str]:
            async with limit:
                return await grade_one(client, model, by_id[qid].query, texts[qid, link])

        todo = sorted(texts)
        answers = await _gathered([graded(qid, link) for qid, link in todo])
        rows: list[dict[str, Any]] = [
            {"query_id": qid, "link": link, "grade": g, "error": err, "judge": fp}
            for (qid, link), (g, err) in zip(todo, answers, strict=True)
        ]
        orders: Orders = {}
        if args.pairwise:

            async def compared(q: RecordedQuery, base: str, loom: str) -> None:
                async with limit:
                    pair = await compare(client, model, q.query, base, loom)
                orders.update(zip(((q.query_id, o) for o in ORDERS), pair, strict=True))

            lists = []
            for q in queries:
                mine = {link: text for (qid, link), text in texts.items() if qid == q.query_id}
                base, loom = _sides(pools[q.query_id], mine)
                if base and loom:
                    lists.append(compared(q, render(base, mine), render(loom, mine)))
            await _gathered(lists)
            rows += [
                {"query_id": qid, "order": o, "better": orders[qid, o], "judge": fp}
                for qid, o in sorted(orders)
            ]
    _write_private(_judged_out(args), rows)
    grades: Grades = {(qid, link): g for (qid, link), (g, _) in zip(todo, answers, strict=True)}
    return _Judged(fp, grades, orders)


def reuse(path: Path, pools: Mapping[str, list[PoolItem]], *, pairwise: bool) -> _Judged:
    """The judgements of an earlier `--judge` run of the same replay, of one judge."""
    rows = _jsonl(path, "--from-judged")
    try:
        fp = _gate.rows_fingerprint(rows, source=str(path))
    except _gate.MixedFingerprintError as e:
        raise replay.InputError(str(e)) from e
    pooled = {(qid, i.link) for qid, items in pools.items() for i in items}
    grades: Grades = {}
    orders: Orders = {}
    for n, row in enumerate(rows, 1):
        qid, link, grade, order = (
            row.get("query_id"),
            row.get("link"),
            row.get("grade"),
            row.get("order"),
        )
        if order in ORDERS and qid in pools and row.get("better") in (*_BETTER, None):
            orders[str(qid), str(order)] = row["better"]
        elif (qid, link) in pooled and (grade is None or (type(grade) is int and grade in _GRADES)):
            grades[str(qid), str(link)] = grade
        else:
            raise replay.InputError(
                f"--from-judged {path} judgement {n} is not of a document or a query this "
                "replay pooled; judge again with --judge"
            )
    if pairwise:
        for qid, items in pools.items():
            base, loom = _sides(items, (link for q, link in grades if q == qid))
            if base and loom and any((qid, o) not in orders for o in ORDERS):
                raise replay.InputError(
                    f"--from-judged {path} holds no order-swapped comparison of query {qid}; "
                    "judge again with --judge --pairwise"
                )
    return _Judged(fp, grades, orders if pairwise else {})


def _judged_out(args: argparse.Namespace) -> Path:
    return Path(args.judged_out) if args.judged_out else Path(args.out) / "judged.jsonl"


def _audit_out(args: argparse.Namespace) -> Path:
    return Path(args.human_audit_out) if args.human_audit_out else Path(args.out) / "audit.jsonl"


@dataclass(frozen=True, slots=True)
class _Scored:
    """Each query's measures per system, and the queries no measure stands for."""

    scores: dict[str, dict[str, dict[str, float]]]
    broken: set[str]
    no_relevant: set[str]

    def outcome(self, query_id: str) -> str:
        if query_id in self.broken:
            return "judge_error"
        return "no_relevant" if query_id in self.no_relevant else "measured"


def score(
    queries: Sequence[RecordedQuery], pools: Mapping[str, list[PoolItem]], grades: Grades, k: int
) -> _Scored:
    """nDCG@k and recall@k of each system per query over its judged documents; a query
    with a judge error is broken, one with nothing graded above 0 has no relevant."""
    scored = _Scored({}, set(), set())
    for q in queries:
        qid = q.query_id
        qrels = {i.link: grades[qid, i.link] for i in pools[qid] if (qid, i.link) in grades}
        if any(g is None for g in qrels.values()):
            scored.broken.add(qid)
            continue
        gains: dict[str, int] = {link: g for link, g in qrels.items() if g is not None}
        if not any(g > 0 for g in gains.values()):
            scored.no_relevant.add(qid)
            continue
        base, loom = _sides(pools[qid], gains)
        scored.scores[qid] = {
            system: {
                "ndcg": graded_ndcg(ranked, gains, k),
                "recall": graded_recall(ranked, gains, k),
            }
            for system, ranked in (("baseline", base), ("loom", loom))
        }
    return scored


def _classes(queries: Sequence[RecordedQuery]) -> dict[str, list[str]]:
    """The query ids of each class present, in the classes' order."""
    by_class: dict[str, list[str]] = {c: [] for c in CLASSES}
    for q in queries:
        by_class[q.cls].append(q.query_id)
    return {c: ids for c, ids in by_class.items() if ids}


def _pool_rows(
    by_class: Mapping[str, list[str]],
    pools: Mapping[str, list[PoolItem]],
    grades: Grades,
    scored: _Scored,
) -> list[dict[str, Any]]:
    rows = []
    for cls, ids in by_class.items():
        items = [i for qid in ids for i in pools[qid]]
        judged = [(i.query_id, i.link) in grades for i in items]
        rows.append(
            {
                "class": cls,
                "pooled": len(items),
                "both": sum(bool(i.in_baseline and i.in_loom) for i in items),
                "baseline_only": sum(bool(i.in_baseline and not i.in_loom) for i in items),
                "loom_only": sum(bool(i.in_loom and not i.in_baseline) for i in items),
                "unjudged_baseline": sum(
                    bool(i.in_baseline) and not j for i, j in zip(items, judged, strict=True)
                ),
                "unjudged_loom": sum(
                    bool(i.in_loom) and not j for i, j in zip(items, judged, strict=True)
                ),
                "no_relevant": sum(qid in scored.no_relevant for qid in ids),
                "broken": sum(qid in scored.broken for qid in ids),
            }
        )
    return rows


def _measure_rows(by_class: Mapping[str, list[str]], scored: _Scored) -> list[dict[str, Any]]:
    rows = []
    for cls, ids in by_class.items():
        measured = [scored.scores[qid] for qid in ids if qid in scored.scores]
        for system in ("baseline", "loom"):
            row: dict[str, Any] = {"class": cls, "system": system, "queries": len(measured)}
            for measure in ("ndcg", "recall"):
                row[measure] = rounded(mean(s[system][measure] for s in measured))
            rows.append(row)
    return rows


def gates(
    args: argparse.Namespace,
    by_class: Mapping[str, list[str]],
    scored: _Scored,
    judge_ctx: _gate.JudgeContext,
) -> list[tuple[str, str, _gate.GateResult | _gate.WithheldResult]]:
    """Loom against the baseline per class and measure, under the judge's trust; a class
    whose every query has nothing relevant has no gate."""
    out = []
    for cls, ids in by_class.items():
        keys = [qid for qid in ids if qid not in scored.no_relevant]
        if not keys:
            continue
        broken = {qid: "judge_error" for qid in keys if qid in scored.broken}
        for measure in ("ndcg", "recall"):
            side = {
                system: {
                    q: [None if q in broken else scored.scores[q][system][measure]] for q in keys
                }
                for system in ("baseline", "loom")
            }
            result = _gate.paired_score_gate(
                side["baseline"],
                side["loom"],
                judge=judge_ctx,
                clusters={q: q for q in keys},
                band_pp=args.gate_band,
                min_delta_pp=args.gate_min_delta,
                seed=args.seed,
                broken_a=broken,
                broken_b=broken,
                failure_limit=args.gate_failure_limit,
            )
            out.append((cls, measure, result))
    return out


def _audit_rows(
    by_class: Mapping[str, list[str]],
    drawn: Sequence[AuditItem],
    labels: Mapping[str, int],
    grades: Grades,
) -> list[dict[str, Any]]:
    cls_of = {qid: cls for cls, ids in by_class.items() for qid in ids}
    pairs: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)
    for a in drawn:
        judged = grades.get((a.query_id, a.link))
        if a.audit_id in labels and judged is not None:
            pairs[cls_of[a.query_id]].append((judged, labels[a.audit_id]))
    every = [p for cls in by_class for p in pairs[cls]]
    return [
        agreement("all", every),
        *(agreement(cls, pairs[cls]) for cls in by_class if pairs[cls]),
    ]


def _pairwise_rows(by_class: Mapping[str, list[str]], orders: Orders) -> list[dict[str, Any]]:
    rows = []
    for cls, ids in by_class.items():
        pairs = [
            (orders[q, ORDERS[0]], orders[q, ORDERS[1]]) for q in ids if (q, ORDERS[0]) in orders
        ]
        told = Counter(outcome(x, y) for x, y in pairs)
        judged = [(x, y) for x, y in pairs if x is not None and y is not None]
        agree = sum(consistent(x, y) for x, y in judged)
        rows.append(
            {
                "class": cls,
                "compared": len(pairs),
                "wins": told["loom"],
                "ties": told["tie"],
                "losses": told["baseline"],
                "order_dependent": len(judged) - agree,
                "position_consistency": rounded(agree / len(judged)) if judged else None,
                "broken": told[None],
                "not_compared": len(ids) - len(pairs),
            }
        )
    return rows


def _query_rows(
    queries: Sequence[RecordedQuery], scored: _Scored, *, show_queries: bool
) -> list[dict[str, Any]]:
    rows = []
    for q in queries:
        qid = q.query_id
        measured = scored.scores.get(qid, {})
        row: dict[str, Any] = {
            "id": qid,
            "kind": q.cls,
            "cluster": qid,
            "outcome": scored.outcome(qid),
            "metrics": {s: {m: rounded(v) for m, v in ms.items()} for s, ms in measured.items()},
        }
        if show_queries:
            row["query"] = q.query
        rows.append(row)
    return rows


def _audit(
    args: argparse.Namespace,
    queries: Sequence[RecordedQuery],
    pools: Mapping[str, list[PoolItem]],
    grades: Grades,
) -> tuple[list[AuditItem], dict[str, int]]:
    """The sample drawn for people from the documents the judge graded, written to
    `--human-audit-out` by a `--judge` run, and the grades `--human-audit-labels` gives."""
    graded = [i for q in queries for i in pools[q.query_id] if (q.query_id, i.link) in grades]
    drawn = draw_audit(graded, args.human_audit_share, args.seed)
    if args.judge:
        text = {q.query_id: q.query for q in queries}
        _write_private(
            _audit_out(args),
            (
                {
                    "audit_id": a.audit_id,
                    "query_id": a.query_id,
                    "query": text[a.query_id],
                    "address": a.address,
                    "link": a.link,
                }
                for a in drawn
            ),
        )
    by_id = {a.audit_id: a for a in drawn}
    labels = read_labels(Path(args.human_audit_labels), by_id) if args.human_audit_labels else {}
    return drawn, labels


async def run(
    args: argparse.Namespace, replayed: replay.Replayed, *, instrument: Mapping[str, Any]
) -> tuple[dict[str, Any], bool]:
    """The judged phase of a complete replay: the report's `judged` block, and whether a
    gate `--gate` asked for failed or was refused."""
    result = replayed.result
    queries = [q for q in replayed.recording.queries if q.query_id in result.ranked]
    pools = {q.query_id: pool(q.query_id, result.ranked[q.query_id]) for q in queries}
    if args.from_judged:
        judged = reuse(Path(args.from_judged), pools, pairwise=args.pairwise)
    else:
        judged = await judge(args, replayed, queries, pools)
    drawn, labels = _audit(args, queries, pools, judged.grades)
    gold: _gate.GoldProvenance | None = (
        "person_verified" if drawn and len(labels) == len(drawn) else None
    )
    try:
        judge_ctx = _gate.judge_context(
            args,
            fingerprint=judged.fingerprint,
            judge_models=(args.judge_model,) if args.judge_model else (),
            arms={},  # neither system answers with a model, so no judge grades its own
            gold=gold,
        )
    except ValueError as e:
        raise replay.InputError(str(e)) from e
    by_class = _classes(queries)
    scored = score(queries, pools, judged.grades, result.options.k)
    gated = gates(args, by_class, scored, judge_ctx)
    for cls, measure, res in gated:
        print(f"parity: judged {cls} {measure}", file=sys.stderr)
        print("\n".join(_gate.printed_lines(res, args)), file=sys.stderr)
    refused = args.gate and gold is None
    if refused:
        line = REFUSED_GATE.format(labelled=len(labels), drawn=len(drawn))
        print(f"parity: {line}", file=sys.stderr)
    block = {
        "judge": judged.fingerprint,
        "judge_model": args.judge_model or "",
        "instrument": dict(instrument),
        "verdict": _gate.worst(res.verdict for _, _, res in gated) if gated else None,
        "pool": _pool_rows(by_class, pools, judged.grades, scored),
        "metrics": _measure_rows(by_class, scored),
        "gates": [
            {"class": cls, "metric": measure, **res.as_dict(), "lines": res.lines()}
            for cls, measure, res in gated
        ],
        "audit": {
            "drawn": len(drawn),
            "labelled": len(labels),
            "agreement": _audit_rows(by_class, drawn, labels, judged.grades),
        },
        "pairwise": _pairwise_rows(by_class, judged.orders) if args.pairwise else None,
        "rows": _query_rows(queries, scored, show_queries=result.options.show_queries),
    }
    failed = args.gate and (refused or any(res.verdict == "fail" for _, _, res in gated))
    return block, failed

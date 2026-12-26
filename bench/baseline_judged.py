"""The parity replay's judged phase: a judge model grades both systems' pooled results, a
seeded sample of the graded documents goes to people, and Loom's graded measures are
compared with the baseline's per class through the bench gate.

`bench/baseline_replay.py --judge` runs it after the coverage and retrieval phases, only
on request: it spends one judge call per pooled document, two per compared query.

1. Pool. Per measured query, the union of the baseline's first k documents and Loom's,
   keyed by upstream link, each document once. A document Loom holds no text of for the
   query's principal at the query's time (an unmapped baseline document, one Loom lacks)
   is unjudged: counted per system and never graded as irrelevant, which would reward the
   system that missed it for the other's broken link.
2. Grade. The judge grades each pooled document's text, read with `knowledge.get` under
   the query's principal's token at the query's time, or at the present as the replay
   reads under `--op search.query` (for a document edited since, the passages of that
   time), 0, 1 or 2 against the query, at temperature 0 and in sorted
   (query, link) order; a request the provider fails (a 429, a 5xx, a transport error)
   is sent again after the answer's `Retry-After`, else with a doubling backoff, up to
   `JUDGE_ATTEMPTS` sends, before it counts as a judge error. Every grade goes to
   `--judged-out` with the judge's fingerprint and the replay's identity, also from a
   phase stopped part way or one that judged nothing; `--from-judged` reads a whole
   phase's back instead of calling the judge, for the same replay only.
3. Audit. `--human-audit-share` of the pooled documents with text, drawn with `--seed`
   over the sorted pool, go to `--human-audit-out` without the judge's grades, so people
   grade them blind; `--human-audit-labels` reads their grades back, and the report gives
   the judge's exact and binary agreement with them with Wilson lower bounds. The judged
   file records the share, and `--from-judged` draws the sample again with it.
4. Measures and gates. Per query and system, nDCG@k with the grade as the gain and
   recall@k over the documents graded above 0, unjudged documents left out of the
   ranking. A judge error breaks its query in both systems; a query with nothing graded
   above 0 has no measure. Per class and measure, Loom is compared with the baseline by
   `_gate.paired_score_gate` over queries, a class of fewer than `_gate.FEW_CLUSTERS`
   keeping a verdict only when the sign-flip test confirms it; the verdict reads advisory
   unless people labelled every drawn document and a trust snapshot of the judge's
   fingerprint passes.
5. Pairwise (`--pairwise`). The judge compares each query's two result lists twice, each
   shown first once and both cut to one length; a verdict that changes with the order is
   a tie, and a judge error is broken, never a tie.

A stand-in model, a bad flag or a file the phase cannot read or write refuses the run
before the replay's first query (`prepare`). The audit file holds query text, and the
judged file query ids and document links: both are written readable by their owner alone.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import hashlib
import json
import math
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import httpx

try:
    from loom.parity import replay
except ModuleNotFoundError:  # `bench/judge_configs.py` imports this module with no SDK installed
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
    from loom.parity import replay
from loom._address import server_shown
from loom._files import write_atomic
from loom.errors import LoomError
from loom.parity.measures import mean, rounded
from loom.parity.recording import RecordedQuery
from loom.parity.thresholds import CLASSES
from loom.transport import Transport, checked_base_url, parse_retry_after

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
# Sends of one judge request: a 429, a 5xx or a transport error is the provider's, not the
# judgement, so the request goes again after the answer's Retry-After, at most
# JUDGE_RETRY_AFTER_MAX_S, or without one after JUDGE_BACKOFF_S, doubled before each next send.
JUDGE_ATTEMPTS = 4
JUDGE_BACKOFF_S = 1.0
JUDGE_RETRY_AFTER_MAX_S = 60.0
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
# What every row of a judged file names; its first row holds these alone, so the file of a
# phase that judged nothing still names its judge, its replay and its audit share.
_NAMED = frozenset({"judge", "replay", "audit_share"})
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
    other hits, one item per document: a hit joins an earlier one of its link, else of
    its address, and each system keeps its first rank of it. A document gets text only
    when Loom holds it for the query's principal or a Loom hit names it."""
    entries: list[_Entry] = []
    keyed: dict[str, _Entry] = {}

    def entry_of(hit: replay.RankedHit, rank: int) -> _Entry:
        entry = (keyed.get(hit.link) if hit.link else None) or keyed.get(hit.address)
        if entry is None:
            entry = _Entry(hit.link or hit.address or f"rank:{rank}", None, "")
            entries.append(entry)
        if entry.address is None and hit.state == "present":
            entry.address, entry.namespace = hit.address, hit.namespace
        for key in (hit.link, hit.address):
            if key:
                keyed.setdefault(key, entry)
        return entry

    for rank, hit in enumerate(ranked.baseline, 1):
        entry = entry_of(hit, rank)
        entry.in_baseline = entry.in_baseline or rank
    for rank, hit in enumerate(ranked.loom, 1):
        entry = entry_of(hit, rank)
        entry.in_loom = entry.in_loom or rank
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


async def _ask(client: httpx.AsyncClient, model: str, system: str, prompt: str) -> str:
    """The judge's reply to one request. A 429, a 5xx or a transport error sends it again
    after `_backoff`, up to JUDGE_ATTEMPTS sends in all, and the last send's error raises."""
    send = functools.partial(
        judges.achat,
        client,
        model,
        prompt,
        max_tokens=JUDGE_MAX_TOKENS,
        system=system,
        json_object=True,
    )
    for attempt in range(JUDGE_ATTEMPTS - 1):
        failed: httpx.Response | None = None
        try:
            return await send()
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429 and e.response.status_code < 500:
                raise
            failed = e.response
        except httpx.TransportError:
            pass
        await asyncio.sleep(_backoff(attempt, failed))
    return await send()


def _backoff(attempt: int, failed: httpx.Response | None) -> float:
    """Seconds before a failed judge request's next send: the failed answer's Retry-After
    (seconds or an HTTP date), at most JUDGE_RETRY_AFTER_MAX_S, else JUDGE_BACKOFF_S doubled
    per send. The wait is no part of the judgement, so the judge's fingerprint leaves it out."""
    asked = parse_retry_after(failed.headers.get("retry-after")) if failed is not None else None
    return JUDGE_BACKOFF_S * 2**attempt if asked is None else min(asked, JUDGE_RETRY_AFTER_MAX_S)


async def grade_one(
    client: httpx.AsyncClient, model: str, query: str, doc: str
) -> tuple[int | None, str]:
    """The judge's grade of the document for the query and ''; None and why for a failed
    call or a reply that is not a grade."""
    prompt = f"Search query: {query}\n\nDocument:\n{doc}"
    try:
        reply = await _ask(client, model, RELEVANCE_SYSTEM, prompt)
    except (httpx.HTTPError, ValueError) as e:
        return None, f"call_failed: {type(e).__name__}"
    grade = str(_reply(reply).get("grade"))  # 2 or "2", as compare_once reads "1" or 1
    return (int(grade), "") if grade in {str(g) for g in _GRADES} else (None, "unparsed")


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
        reply = await _ask(client, model, PAIRWISE_SYSTEM, prompt)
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


def read_labels(path: Path) -> list[tuple[str, int]]:
    """Each label's (audit id, grade), read before the replay's first request; the labeler
    is checked and dropped, so no report can name one."""
    votes: list[tuple[str, int]] = []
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
        votes.append((aid, grade))
    return votes


def majority(votes: Iterable[tuple[str, int]], drawn: Container[str]) -> dict[str, int]:
    """People's grade of each drawn document, the majority of its labels; a tie leaves the
    document unlabelled. A label of a document the seed did not draw refuses the file."""
    tallies: defaultdict[str, Counter[int]] = defaultdict(Counter)
    for aid, grade in votes:
        if aid not in drawn:
            raise replay.InputError(f"labels file names {aid}, which this seed did not draw")
        tallies[aid][grade] += 1
    labels = {}
    for aid, counted in tallies.items():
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
        "exact_lower": round(wilson_lower(exact, n), 4) if n else None,
        "binary": rounded(binary / n) if n else None,
        "binary_lower": round(wilson_lower(binary, n), 4) if n else None,
        "confusion": dict(sorted(Counter(f"{j}/{p}" for j, p in pairs).items())),
    }


def _write_private(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    """JSON lines readable by their owner alone, as the report is: the audit file holds
    query text, the judged file query ids and document links."""
    text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    write_atomic(path, text.encode(), mode=0o600)


async def _health(server: str) -> dict[str, Any]:
    """The server's `/v1/health`; `server` is checked (`checked_base_url`), so it holds no
    `user:password@`."""
    path = "/v1/health"
    shown = f"{server_shown(server)}{path}"
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{server}{path}", timeout=30)
    except httpx.HTTPError as e:
        raise SystemExit(
            f"parity: {shown} was not answered ({type(e).__name__}): no judged run"
        ) from e
    if r.status_code != 200:
        raise SystemExit(f"parity: {shown} answered {r.status_code}: no judged run")
    try:
        health = r.json()
    except ValueError:  # such as a proxy's page at the address given
        health = None
    if not isinstance(health, dict):
        raise SystemExit(f"parity: {shown} answered no JSON object: no judged run")
    return health


@dataclass(frozen=True, slots=True)
class Prepared:
    """What the judged phase reads before the replay's first request, so a stand-in model
    or a bad file refuses the run before it spends anything: the server's embedder and
    build, which the report records; the judge's context, its gold set once people
    labelled the sample; the rows `--from-judged` names; each label's (audit id, grade);
    and the share of the graded documents the audit sample draws."""

    instrument: dict[str, Any]
    judge: _gate.JudgeContext
    reused: list[dict[str, Any]]
    votes: list[tuple[str, int]]
    audit_share: float


def _recorded_share(rows: Sequence[Mapping[str, Any]], path: Path) -> float:
    """The audit share a judged file's rows record: the one that drew the sample people
    labelled, so `--from-judged` draws it again."""
    share = rows[0].get("audit_share")
    one = all(row.get("audit_share") == share for row in rows)
    if not one or type(share) not in (int, float) or not 0 < share <= 1:
        raise replay.InputError(
            f"--from-judged {path} records no one audit share; judge again with --judge"
        )
    return float(share)


def prepare(args: argparse.Namespace, base_url: str) -> Prepared:
    """The phase's inputs, checked before any query or judge call: `SystemExit` with the
    line for a stand-in embedder or judge, `replay.InputError` for a server address the
    replay would refuse, a file the phase could not read or write, or a `--judge-model`
    other than the one `--from-judged` was judged with."""
    try:
        server = checked_base_url(base_url)
    except LoomError as e:  # the replay's refusal, before anything is sent
        raise replay.InputError(f"the server: {e}") from e
    measured = run_metadata(asyncio.run(_health(server)))
    require_real_embedder(measured)
    if args.judge_model:
        judges.require_real_judge(args.judge_model)
    reused: list[dict[str, Any]] = []
    if args.from_judged:
        reused = _jsonl(args.from_judged, "--from-judged")
        if any(row.get("stopped") for row in reused):
            raise replay.InputError(
                f"--from-judged {args.from_judged} is of a judged phase that stopped part way; "
                "judge again with --judge"
            )
    else:
        for flag, path in (
            ("--judged-out", args.judged_out),
            ("--human-audit-out", args.human_audit_out),
        ):
            # A file the phase could not write once it has judged, as the replay refuses `--out`.
            if path is not None and (path.is_dir() or not replay.writable_folder(path.parent)):
                raise replay.InputError(f"{flag} {path}: the file cannot be written there")
    try:
        fp = (
            _gate.rows_fingerprint(reused, source=str(args.from_judged))
            if args.from_judged
            else fingerprint_of(FINGERPRINT_NAME, models=(args.judge_model,))
        )
        ctx = _gate.judge_context(
            args,
            fingerprint=fp,
            judge_models=(args.judge_model,) if args.judge_model else (),
            arms={},  # neither system answers with a model, so no judge grades its own
            gold=None,
        )
    except ValueError as e:  # a mixed fingerprint, or a trust file that cannot be read
        raise replay.InputError(str(e)) from e
    share = args.human_audit_share
    if args.from_judged:  # rows_fingerprint has refused a file of no rows
        share = _recorded_share(reused, args.from_judged)
    if args.from_judged and args.judge_model:
        # The report names the model beside the file's fingerprint: they must agree.
        named = fingerprint_of(FINGERPRINT_NAME, models=(args.judge_model,))
        if named != fp:
            raise replay.InputError(
                f"--judge-model {args.judge_model} judges as {named}, not as {fp}, which "
                f"--from-judged {args.from_judged} names"
            )
    votes = read_labels(args.human_audit_labels) if args.human_audit_labels else []
    return Prepared(measured, ctx, reused, votes, share)


def judge_client() -> httpx.AsyncClient:
    """The client judge calls go through, apart from Loom's: it never carries a Loom token."""
    return httpx.AsyncClient()


# The replay's inputs that choose the queries, the documents Loom holds and the time each
# is read at: a judged file is read back only by a replay of the same ones.
REPLAY_INPUTS = ("recording_sha256", "map_sha256", "k", "classes", "as_of", "sample", "seed", "op")


def replay_id(inputs: Mapping[str, Any], pools: Mapping[str, Sequence[PoolItem]]) -> str:
    """What a judged file is of: the replay's inputs and every document it pooled, so
    `--from-judged` refuses the file of another replay, or of one Loom answered otherwise,
    in place of counting the documents it never judged as unjudged."""
    key = {
        "inputs": {name: inputs[name] for name in REPLAY_INPUTS},
        "pool": [
            [i.query_id, i.link, i.address, i.namespace]
            for qid in sorted(pools)
            for i in pools[qid]
        ],
    }
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:24]


def _text(answer: Mapping[str, Any]) -> str:
    """The first JUDGE_DOC_CHARS characters of a found document's text: its content, or
    for one edited since the time asked (`as_recorded: identified`) the passages of that
    time, in document order."""
    content = answer.get("content")
    if content is None and isinstance(passages := answer.get("passages"), list):
        content = "\n\n".join(str(p.get("content") or "") for p in passages if isinstance(p, dict))
    return str(content or "")[:JUDGE_DOC_CHARS]


async def read_texts(
    replayed: replay.Replayed,
    queries: Sequence[RecordedQuery],
    pools: Mapping[str, list[PoolItem]],
    digest: str,
) -> dict[str, dict[str, str]]:
    """Query id -> link -> the text the judge reads (`_text`), for each pooled document Loom
    holds, read under its query's principal's token at the time the replay read it
    (`replay.known_as_of`: the query's, or the present under `search.query`), through the
    replay's reader of each label (`replay.reader_labels`), so each token reads a document
    once per namespace and time. A read at a past time answers the whole text: it takes no
    `chars`, so it has no next page; a read of now answers at least its first page, which
    the reply budget's floor keeps longer than JUDGE_DOC_CHARS.

    A baseline document's read repeats the one the coverage phase sent, under its own
    request id (`judged-get`): the replay keeps no document text, so phases 1 and 2 hold
    none in memory for a run that never judges, and the request ledger tells the judged
    phase's reads apart. The repeats number at most k per query, beside the paid judge calls."""
    server = checked_base_url(replayed.server)  # the replay checked it
    options = replayed.result.options
    token_of = {
        label: replay.token_for(label, replayed.tokens, replayed.default_token)
        for label in {replay.label_of(q) for q in queries}
    }
    readers = replay.reader_labels(token_of)
    # (reader, namespace, address, time) -> the (query id, link) of each pooled item it reads.
    wanted: defaultdict[tuple[str, str, str, str], list[tuple[str, str]]] = defaultdict(list)
    for q in queries:
        reader, as_of = readers[replay.label_of(q)], replay.known_as_of(q, options)
        for item in pools[q.query_id]:
            if item.address:
                wanted[reader, item.namespace, item.address, as_of].append((q.query_id, item.link))
    read: dict[tuple[str, str, str, str], str] = {}
    async with contextlib.AsyncExitStack() as stack:
        transports: dict[str, Transport] = {}
        for reader in sorted(set(readers.values())):
            transports[reader] = Transport(server, token_of[reader], consumer=replay.CONSUMER)
            stack.push_async_callback(transports[reader].close)

        async def fetch(_: int, key: tuple[str, str, str, str]) -> None:
            reader, namespace, address, as_of = key
            body = {"namespace": namespace, "source_uri": address}
            if as_of:
                body["known_as_of"] = as_of
            rid = replay.request_id(
                digest, "judged-get", reader, "|".join((namespace, address, as_of))
            )
            answer, _ = await replay.call(
                transports[reader], reader, "knowledge.get", body, rid, wanted[key][0][0]
            )
            read[key] = _text(answer) if answer and answer.get("found") is True else ""

        await replay.each(sorted(wanted), fetch)
    by_query: defaultdict[str, dict[str, str]] = defaultdict(dict)
    for key, text in read.items():
        if text:
            for qid, link in wanted[key]:
                by_query[qid][link] = text
    return by_query


@dataclass(frozen=True, slots=True)
class _Judged:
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
    fp: str,
    of: str,
) -> _Judged:
    """Grade every pooled document with text and, with `--pairwise`, compare each query's
    lists in both orders. Every judgement made goes to `--judged-out` with the judge's
    fingerprint, `of`, the replay's (`replay_id`), and the audit sample's share (`_NAMED`),
    after a row of those alone, also when the phase stops before the last one, since each
    was paid for; the file of a stopped phase ends in a `stopped` row, which
    `--from-judged` refuses."""
    model = args.judge_model
    workers = args.judge_workers
    texts = await read_texts(replayed, queries, pools, of)
    by_id = {q.query_id: q for q in queries}
    graded: dict[tuple[str, str], tuple[int | None, str]] = {}
    orders: Orders = {}
    stopped = True
    try:
        async with judge_client() as client:

            async def grade(_: int, pair: tuple[str, str]) -> None:
                qid, link = pair
                graded[pair] = await grade_one(client, model, by_id[qid].query, texts[qid][link])

            pairs = [(qid, link) for qid in sorted(texts) for link in sorted(texts[qid])]
            await replay.each(pairs, grade, workers)
            if args.pairwise:
                lists: list[tuple[RecordedQuery, str, str]] = []
                for q in queries:
                    docs = texts.get(q.query_id, {})
                    base, loom = _sides(pools[q.query_id], docs)
                    if base and loom:
                        lists.append((q, render(base, docs), render(loom, docs)))

                async def compared(_: int, shown: tuple[RecordedQuery, str, str]) -> None:
                    q, base, loom = shown
                    pair = await compare(client, model, q.query, base, loom)
                    orders.update(zip(((q.query_id, o) for o in ORDERS), pair, strict=True))

                await replay.each(lists, compared, workers)
        stopped = False
    finally:
        # The phase's row, _NAMED alone, so the file of a phase that judged nothing reads back.
        rows: list[dict[str, Any]] = [{}]
        rows += [
            {"query_id": qid, "link": link, "grade": g, "error": err}
            for (qid, link), (g, err) in sorted(graded.items())
        ]
        rows += [
            {"query_id": qid, "order": o, "better": orders[qid, o]} for qid, o in sorted(orders)
        ]
        if stopped:
            rows.append({"stopped": True})
        named = {"judge": fp, "replay": of, "audit_share": args.human_audit_share}
        _write_private(_judged_out(args), ({**row, **named} for row in rows))
    return _Judged({key: g for key, (g, _) in graded.items()}, orders)


def reuse(
    rows: Sequence[Mapping[str, Any]],
    path: Path,
    pools: Mapping[str, list[PoolItem]],
    *,
    of: str,
    pairwise: bool,
) -> _Judged:
    """The judgements an earlier `--judge` run of the same replay, `of` (`replay_id`),
    wrote to `path`."""
    if any(row.get("replay") != of for row in rows):
        raise replay.InputError(
            f"--from-judged {path} is of another replay: the recording, the map, --k, "
            "--classes, --as-of, --sample, --seed or the pooled documents differ; judge again "
            "with --judge"
        )
    pooled = {(qid, i.link) for qid, items in pools.items() for i in items}
    grades: Grades = {}
    orders: Orders = {}
    judged: defaultdict[str, list[str]] = defaultdict(list)
    for n, row in enumerate(rows, 1):
        if row.keys() <= _NAMED:  # the phase's row, which holds no judgement
            continue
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
            judged[str(qid)].append(str(link))
        else:
            raise replay.InputError(
                f"--from-judged {path} judgement {n} is not of a document or a query this "
                "replay pooled; judge again with --judge"
            )
    if pairwise:
        for qid, items in pools.items():
            base, loom = _sides(items, judged.get(qid, ()))
            if base and loom and any((qid, o) not in orders for o in ORDERS):
                raise replay.InputError(
                    f"--from-judged {path} holds no order-swapped comparison of query {qid}; "
                    "judge again with --judge --pairwise"
                )
    return _Judged(grades, orders if pairwise else {})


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
                # A class of few queries: the bootstrap interval alone carries no verdict.
                confirm_few_clusters=_gate.FEW_CLUSTERS,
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
    prepared: Prepared,
) -> tuple[list[AuditItem], dict[str, int]]:
    """The sample drawn for people from the documents the judge graded, written to
    `--human-audit-out` by a `--judge` run, and the grades people's labels give."""
    graded = [i for q in queries for i in pools[q.query_id] if (q.query_id, i.link) in grades]
    drawn = draw_audit(graded, prepared.audit_share, args.seed)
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
    return drawn, majority(prepared.votes, {a.audit_id for a in drawn})


async def run(
    args: argparse.Namespace, replayed: replay.Replayed, *, prepared: Prepared
) -> tuple[dict[str, Any], bool]:
    """The judged phase of a complete replay: the report's `judged` block, and whether a
    gate `--gate` asked for failed or was refused."""
    result = replayed.result
    queries = [q for q in replayed.recording.queries if q.query_id in result.ranked]
    pools = {q.query_id: pool(q.query_id, result.ranked[q.query_id]) for q in queries}
    fp = prepared.judge.fingerprint
    of = replay_id(result.inputs, pools)
    if args.from_judged:
        judged = reuse(prepared.reused, args.from_judged, pools, of=of, pairwise=args.pairwise)
    else:
        judged = await judge(args, replayed, queries, pools, fp, of)
    drawn, labels = _audit(args, queries, pools, judged.grades, prepared)
    gold: _gate.GoldProvenance | None = (
        "person_verified" if drawn and len(labels) == len(drawn) else None
    )
    by_class = _classes(queries)
    scored = score(queries, pools, judged.grades, result.options.k)
    gated = gates(args, by_class, scored, replace(prepared.judge, gold=gold))
    for cls, measure, res in gated:
        print(f"parity: judged {cls} {measure}", file=sys.stderr)
        print("\n".join(_gate.printed_lines(res, args)), file=sys.stderr)
    refused = args.gate and gold is None
    if refused:
        line = REFUSED_GATE.format(labelled=len(labels), drawn=len(drawn))
        print(f"parity: {line}", file=sys.stderr)
    block = {
        "judge": fp,
        "judge_model": args.judge_model,
        "instrument": dict(prepared.instrument),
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

"""bench/memory_degradation.py: what each tier holds, when a run has no score, and the request
of the prompt hook it measures."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections import defaultdict
from collections.abc import Callable
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from bench import memory_degradation as noise
from server.code.domain.index.remote import reference_tag
from server.memory.workers.usage_fold import UsageFoldResult

DATA = json.loads(noise.DATASET.read_text())
FACTS = DATA["facts"]
TIERS = noise.corpora(FACTS, DATA["control"], plain=True)
HOOK = noise.BENCH_DIR.parent / "integrations/claude-code-plugin/hooks/loom-prompt-recall.mjs"


def _stored(row: noise.Row, **changed: Any) -> dict[str, Any]:
    """What `memory.get` shows of `row` once it is stored."""
    shown = {
        "found": True,
        "status": "active",
        "stage": row.stage,
        "fact_scope": row.only_for or None,
        "tags": list(row.tags),
        "recall_count": 0,
        "embedding_models": ["local"],
    }
    return shown | changed


def test_tiers_nest_and_hold_every_class() -> None:
    assert (len(FACTS), len(DATA["control"])) == (60, 240)
    for arm in ("labelled", "control", "plain"):
        smaller = TIERS["clean/0"]
        for size in (20, 60, 240):
            rows = TIERS[f"{arm}/{size}"]
            assert len(rows) == len(FACTS) + size
            assert rows[: len(smaller)] == smaller
            smaller = rows
    small = noise.corpora(FACTS[: noise.SMALL_FACTS], DATA["control"], plain=False)
    assert [len(rows) - 12 for name, rows in small.items() if "control" not in name] == [
        0,
        4,
        12,
        48,
    ]
    assert {row.kind for row in small["labelled/4"]} == {"fact", *noise.CLASSES}
    # Each fact has one distractor of each class once the noise is 80 percent.
    assert len({row.key for row in TIERS["labelled/240"]}) == 300


def test_no_prompt_repeats_the_phrase_its_fact_opens_with() -> None:
    """A repeated phrase makes a fact easy to find, and every gate is relative to that."""

    def words(text: str) -> list[str]:
        fillers = {"a", "an", "the", "my", "our", "this", "some", "its"}
        return [w for w in re.findall(r"[\w'-]+", text.lower()) if w not in fillers]

    def repeats(fact: dict[str, Any]) -> bool:
        return tuple(words(fact["text"])[:2]) in pairwise(words(fact["prompt"]))

    assert [fact["id"] for fact in FACTS if repeats(fact)] == []


def _coverage(**states: str) -> dict[str, Any]:
    """A pack's coverage, each section searched whole unless `states` says otherwise."""
    legs = {"memories": "searched", "procedures": "searched"} | states
    return {
        "complete": set(legs.values()) == {"searched"},
        "legs": [{"leg": leg, "state": state} for leg, state in legs.items()],
        "summary": f"Not searched: {', '.join(states)}.",
    }


class _Server:
    """The ops a run sends, over rows in memory. Every search and pack finds every row, and
    `answer` is added to each."""

    def __init__(
        self, store: Callable[[noise.Row], dict[str, Any]] = _stored, **answer: Any
    ) -> None:
        self.store = store
        self.answer = {"coverage": _coverage()} | answer
        self.rows: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        self.prompts: dict[str, list[str]] = defaultdict(list)

    def __call__(self, op: str, body: dict[str, Any], headers: Any = None) -> dict[str, Any]:
        rows = self.rows[body["namespace"]]
        if op in ("memory.bulk_set", "memory.set"):
            entries = body.get("entries", [body])
            for e in entries:
                row = noise.Row(
                    e["memory_key"],
                    e["memory_key"].split("-")[0],
                    e["value"],
                    stage=e.get("stage", ""),
                    only_for=e.get("only_for", ""),
                    tags=tuple(e.get("tags", ())),
                )
                rows[row.key] = self.store(row)
            return {"written": [{"memory_key": e["memory_key"], "memory_id": ""} for e in entries]}
        if op == "memory.get":
            return rows[body["memory_key"]]
        if op == "memory.search":
            if body.get("search_mode") != "semantic":
                self.prompts[body["namespace"]].append(body["query"])
            return {"results": [{"memory_key": key} for key in rows]} | self.answer
        if op == "context.pack":
            self.prompts[body["namespace"]].append(body["prompt"])
            return {"cites": [f"memory:{body['namespace']}/{key}" for key in rows]} | self.answer
        assert op == "/v1/namespace.register"
        return {}


@pytest.fixture
def without_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run with no ClickHouse of its own and with the plugin's two steps left out."""
    monkeypatch.delenv("LOOM_CH_HOST", raising=False)
    monkeypatch.setattr(
        noise,
        "recall_body",
        lambda mode, records: (
            [{"body": r, "headers": {}} for r in records] if mode == "body" else list(records)
        ),
    )


@pytest.mark.usefixtures("without_node")
def test_facts_and_prompts_are_the_same_at_every_tier() -> None:
    server = _Server()
    scores, seen = noise.measure(server, "o", small=True, plain=True)
    facts = [(f["key"], f["text"]) for f in FACTS[:12]]
    assert len(server.rows) == len(seen["disputed_facts"]) == 10
    assert seen["embedding_models"] == ["local"]
    assert len(scores) == 20
    assert {s.degraded for s in scores.values()} == {0}
    prompts = sorted([f["prompt"] for f in FACTS[:12]] * 2)
    for asked in server.prompts.values():
        assert sorted(asked) == prompts
    small = noise.corpora(FACTS[:12], DATA["control"], plain=True)
    assert all([(r.key, r.text) for r in rows[:12]] == facts for rows in small.values())


@pytest.mark.usefixtures("without_node")
def test_a_tier_with_refused_rows_is_not_scored() -> None:
    def refuse_siblings(row: noise.Row) -> dict[str, Any]:
        return {"found": False} if row.kind == "sibling" else _stored(row)

    with pytest.raises(noise.NotValidError, match=r"labelled/48: 12 of 60 .* 12 sibling absent"):
        noise.measure(_Server(refuse_siblings), "o", small=True, plain=False)

    rows = TIERS["labelled/60"]
    stored = {row.key: _stored(row) for row in rows}
    # Six of 120 rows are 5 percent, and one more is not; one fact is too many.
    late = [row.key for row in rows[-7:]]
    assert noise.unproven(rows, stored | {k: {"found": False} for k in late[:6]}, recalls=0) == []
    assert noise.unproven(rows, stored | {k: {"found": False} for k in late}, recalls=0)
    fact = rows[0]
    assert noise.unproven(
        rows, stored | {fact.key: _stored(fact, status="duplicate")}, recalls=0
    ) == ["1 of 120 rows are not live: 1 fact duplicate"]
    # A disputed fact is served: its rank is what the run measures.
    disputed = {fact.key: _stored(fact, status="conflicted")}
    assert noise.unproven(rows, stored | disputed, recalls=0) == []


@pytest.mark.usefixtures("without_node")
@pytest.mark.parametrize("state", ["cut_off", "unavailable"])
def test_a_pack_without_its_memories_is_not_scored(state: str) -> None:
    lost = _Server(coverage=_coverage(memories=state))
    with pytest.raises(noise.NotValidError, match=r"clean-0: 12 packs .* Not searched: memories"):
        noise.measure(lost, "o", small=True, plain=False)

    # The hook asks for procedures too, and no row of the set is one.
    whole = noise.measure(_Server(), "o", small=True, plain=False)
    other = _Server(coverage=_coverage(procedures=state))
    assert noise.measure(other, "o", small=True, plain=False) == whole


@pytest.mark.usefixtures("without_node")
def test_a_fallback_is_counted() -> None:
    words_only = _Server(degraded=["embedder: lexical_only (ReadTimeout)"])
    scores, _ = noise.measure(words_only, "o", small=True, plain=False)
    assert {s.degraded for s in scores.values()} == {12}


@pytest.mark.parametrize("folded", [1, 2])
async def test_the_fold_has_to_take_every_memory_shown(
    monkeypatch: pytest.MonkeyPatch, folded: int
) -> None:
    done: list[str] = []

    class Client:
        async def connect(self) -> None: ...

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            done.append(f"{table} {len(rows)}")

        async def disconnect(self) -> None:
            done.append("disconnect")

    async def run_pass(ch: Any) -> UsageFoldResult:
        return UsageFoldResult(folded=folded)

    async def drain() -> bool:
        done.append("drain")
        return True

    monkeypatch.setattr(noise, "get_client", Client)
    monkeypatch.setattr(noise.usage_fold, "run_pass", run_pass)
    monkeypatch.setattr(noise.usage, "drain", drain)
    short = pytest.raises(noise.NotValidError, match="took 1 memories, not all 2 shown")
    with short if folded < 2 else nullcontext():
        await noise.seed_recalls("o", [("n", "a"), ("n", "b")])
    # The credits the pass buffered land while there is a client to send them.
    assert done == ["loom.memory_usage_events 10", "drain", "disconnect"]


@pytest.mark.parametrize(
    ("kind", "lost"),
    [
        ("speculation", {"stage": ""}),
        ("one_off", {"fact_scope": None}),
        ("sibling", {"tags": []}),
        ("fact", {"tags": []}),
        ("boilerplate", {"recall_count": 0}),
    ],
)
def test_a_label_that_was_not_stored_is_not_scored(kind: str, lost: dict[str, Any]) -> None:
    rows = TIERS["labelled/20"]
    stored = {row.key: _stored(row, recall_count=1000) for row in rows}
    assert noise.unproven(rows, stored, recalls=1000) == []
    row = next(r for r in rows if r.kind == kind)
    (problem,) = noise.unproven(rows, stored | {row.key: stored[row.key] | lost}, recalls=1000)
    assert problem.startswith(f"{row.key} ")


def _scores(n: int, read: str, clean: int, hits: int, wrong: int) -> dict[str, noise.TierScore]:
    return {
        f"clean/0/{read}": noise.TierScore(n, clean, 0),
        f"labelled/48/{read}": noise.TierScore(n, hits, wrong),
        f"plain/48/{read}": noise.TierScore(n, 0, n),
    }


def test_the_gate_fails_on_one_shown_sibling_rule() -> None:
    own, sibling = FACTS[0]["key"], f"sibling-{FACTS[0]['id']}"
    read = noise.Read("labelled/48", "hook", own, noise.Answer([own, sibling], degraded=False))
    shown = noise.score([read])["labelled/48/hook"]
    assert shown == noise.TierScore(1, 1, 1)

    assert noise.missed(_scores(12, "hook", 12, 12, 1), small=True) == [
        "labelled/48/hook: 1 prompts show another repository's rule"
    ]
    # Of 60 prompts, one is under 2 percent and two are over. A search labels it instead.
    assert noise.missed(_scores(60, "hook", 60, 60, 1), small=False) == []
    assert noise.missed(_scores(60, "hook", 60, 60, 2), small=False)
    assert noise.missed(_scores(12, "search", 12, 12, 12), small=True) == []


def test_the_gate_compares_each_tier_with_the_clean_one() -> None:
    assert noise.missed(_scores(12, "search", 11, 10, 0), small=True) == []
    assert noise.missed(_scores(12, "search", 11, 9, 0), small=True)
    assert noise.missed(_scores(60, "hook", 60, 54, 0), small=False) == []
    assert noise.missed(_scores(60, "hook", 60, 53, 0), small=False)
    with pytest.raises(noise.NotValidError, match="search finds 9 of 12 facts with no noise"):
        noise.missed(_scores(12, "search", 9, 9, 0), small=True)


PACK = {
    "section_meta": {
        "memories": {
            "abstain": False,
            "retrieval_confidence": 0.8,
            "citations": ["memory:n/a", "memory:n/b"],
        }
    },
    "blocks": [
        {
            "section": "memories",
            "label": "recall.memories",
            "rendered": '- [memory:n/a by=x] "Use the unit suite."\n- [memory:n/b by=x] "Ask first."',
            "citations": ["memory:n/a", "memory:n/b"],
        }
    ],
}


@pytest.mark.skipif(shutil.which("node") is None, reason="the plugin's hooks run with node")
def test_the_hook_request_is_the_plugins_own(tmp_path: Path) -> None:
    sent: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            headers = {k.lower(): v for k, v in self.headers.items()}
            sent.append((self.path, body, headers))
            answer = json.dumps(PACK).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", noise.OWN_REMOTE], check=True
    )
    scope = {"org": "o", "namespace": "n", "agent": "a"}
    try:
        ran = subprocess.run(
            ["node", str(HOOK), "UserPromptSubmit"],
            input=json.dumps(
                {"cwd": str(tmp_path), "session_id": "read-f01", "prompt": FACTS[0]["prompt"]}
            ),
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=60,
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
                "LOOM_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "LOOM_API_KEY": "test-token",
                **{f"LOOM_{name.upper()}": value for name, value in scope.items()},
            },
        )
    finally:
        server.shutdown()
        server.server_close()

    ((path, body, headers),) = sent
    (request,) = noise.hook_requests(scope, FACTS[:1])
    assert path == "/v1/context.pack"
    # `exclude_keys` names the repository's command rows, which no bench namespace holds.
    assert request["body"] == {k: v for k, v in body.items() if k != "exclude_keys"}
    asked = {k.lower(): v for k, v in request["headers"].items()}
    # Only labels of the ledger row are left out: no other header may decide what is served.
    labels = {
        f"x-loom-{name}" for name in ("call-origin", "caller-type", "conversation-id", "hook-name")
    }
    assert asked == {
        k: v for k, v in headers.items() if k.startswith("x-loom-") and k not in labels
    }
    assert asked["x-loom-lineage"] == "read-f01"
    assert asked["x-loom-repo-ids"] == reference_tag(noise.OWN_REMOTE)

    # And what the hook prints of the answer, but for the block's id, a hash under a key of
    # each home.
    printed = json.loads(ran.stdout)["hookSpecificOutput"]["additionalContext"]
    (rendered,) = noise.recall_body("render", [PACK])
    assert rendered["cites"] == ["memory:n/a", "memory:n/b"]
    block_id = re.compile(r'id="[0-9a-f]{16}"')
    assert block_id.sub("", rendered["text"]) == block_id.sub("", printed)

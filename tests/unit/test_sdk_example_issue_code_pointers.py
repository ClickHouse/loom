"""sdk/python/examples/issue_code_pointers.py: one `code.search` before the agent
starts, the plugins' pointer block from its answer, nothing when the index does not
stand behind it, and no text-generation call for the request it sends.

The example runs through the SDK against the registered `code.search` op over a tiny
index held in memory: the op's own models, routes, legs, calibration and page. The
index's rows are the chunk table's; its lexical read counts query tokens and its vector
read is a cosine on the deployment's default embedder.
"""

from __future__ import annotations

import functools
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from loom import Agent

from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.unit.llm_fake import ScriptedLLM

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "sdk/python/examples/issue_code_pointers.py"
HOOK = ROOT / "integrations/claude-code-plugin/lib/prompt-pack.mjs"

ISSUE = (
    "Uploads fail permanently after one bucket timeout\n\n"
    "When the bucket times out once, the upload is not retried: retry_upload gives up "
    "after the first TransientError instead of backing off. Expected: three attempts "
    "with exponential backoff between them."
)
OTHER_REPOSITORY_ISSUE = (
    "The dashboard chart legend overlaps the axis labels on narrow screens\n\n"
    "On a phone the legend of the weekly spending chart covers the axis labels. "
    "Expected: the legend wraps below the chart."
)


def load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("issue_code_pointers_example", EXAMPLE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _chunk(path: str, start: int, end: int, kind: str, scope: str, content: str) -> dict[str, Any]:
    return {
        "chunk_id": f"{path}:{start}",
        "path": path,
        "start_line": start,
        "end_line": end,
        "kind": kind,
        "scope": scope,
        "content": content,
        "symbol_ids": [],
        "context_description": "",
    }


_CHUNKS = [
    _chunk(
        "src/uploads/retry.py",
        1,
        3,
        "file_header",
        "",
        "import time\n\nfrom uploads.client import Client, TransientError\n",
    ),
    _chunk(
        "src/uploads/retry.py",
        6,
        15,
        "function",
        "uploads.retry::retry_upload",
        "def retry_upload(client, key, body, attempts=3):\n"
        '    """Send one object, retrying a transient upload failure with exponential '
        'backoff."""\n'
        "    policy = BackoffPolicy(attempts)\n"
        "    for delay in policy.delays():\n"
        "        try:\n"
        "            return client.put(key, body)\n"
        "        except TransientError:\n"
        "            time.sleep(delay)\n"
        "    raise UploadFailed(key)\n",
    ),
    _chunk(
        "src/uploads/retry.py",
        18,
        22,
        "class_skeleton",
        "uploads.retry::BackoffPolicy",
        "class BackoffPolicy:\n"
        '    """The delays between the attempts of one upload: exponential, capped."""\n\n'
        "    def delays(self): ...\n",
    ),
    _chunk(
        "src/uploads/client.py",
        20,
        23,
        "function",
        "uploads.client::Client::put",
        "def put(self, key, body):\n"
        '    """Send one object to the bucket; raises TransientError when the bucket times '
        'out."""\n'
        "    return self._session.put(self._url(key), data=body, timeout=self.timeout)\n",
    ),
    _chunk(
        "tests/test_retry.py",
        8,
        11,
        "function",
        "tests.test_retry::test_retry_upload_backs_off",
        "def test_retry_upload_backs_off(fake_client):\n"
        "    fake_client.fail_times(2)\n"
        '    assert retry_upload(fake_client, "k", b"x") == "ok"\n',
    ),
    _chunk(
        "docs/uploads.md",
        1,
        3,
        "other",
        "",
        "# Uploads\n\nA failed upload is retried with exponential backoff. Configure the "
        "attempts in settings.\n",
    ),
]


class CountingEmbedder(FakeNGramEmbedder):
    """The deployment's default embedder, recording each text it is asked to embed."""

    def __init__(self) -> None:
        super().__init__(dim=256)
        self.calls: list[str] = []

    async def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        return await super().embed(text)


class TinyIndex:
    """The reads `code.search` makes of the chunk table, over `_CHUNKS`."""

    def __init__(self, embedder: FakeNGramEmbedder) -> None:
        self._vectors = {c["chunk_id"]: embedder._embed_raw(c["content"]) for c in _CHUNKS}

    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        text = [c["content"].lower() for c in _CHUNKS]
        return {t: sum(t in c for c in text) for t in tokens}, len(_CHUNKS), 40.0

    async def lexical_search_chunks(
        self, org: str, ns: str, model: str, tokens: list[str], idfs: list[float], **kw: Any
    ) -> list[dict[str, Any]]:
        scored = [
            (
                sum(idf for t, idf in zip(tokens, idfs, strict=True) if t in c["content"].lower()),
                c,
            )
            for c in _CHUNKS
        ]
        hits = sorted((s for s in scored if s[0] > 0), key=lambda s: -s[0])
        return [{**c, "lex_score": score} for score, c in hits]

    async def vector_search_chunks(
        self, org: str, ns: str, model: str, vec: list[float], **kw: Any
    ) -> list[dict[str, Any]]:
        rows = [
            {
                **c,
                "distance": 1.0
                - sum(a * b for a, b in zip(vec, self._vectors[c["chunk_id"]], strict=True)),
            }
            for c in _CHUNKS
        ]
        return sorted(rows, key=lambda r: r["distance"])

    async def symbols_fuzzy(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def symbols_named(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def definition_chunks(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def unit_signals(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return {}


class Deployment:
    """What the test reads back: the model client's calls, the embedder's, and the
    bodies and answers of the op."""

    def __init__(self) -> None:
        self.llm = ScriptedLLM(
            ["uploads.retry retry_upload retries a failed upload with exponential backoff"],
            repeat_last=True,
        )
        self.embedder = CountingEmbedder()
        self.requests: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Deployment:
    """A server that holds the tiny index and has every model-backed stage of
    `code.search` configured: a hypothetical-answer model, a concept-expansion model
    and an LLM reranker, each for every kind of question. Its model client and its
    embedder count their calls."""
    import server.llm.client as llm_client
    import server.operations  # noqa: F401 — handlers import wire models lazily
    from server.code.app.search import handler
    from server.embedding import embedder as embedding
    from server.operations.registry import OPERATIONS_BY_NAME

    served = Deployment()
    for name, value in {
        "code_intel_enabled": True,
        # the index features the fixture does not hold
        "code_trace_log_enabled": False,
        "code_search_memo_enabled": False,
        "code_search_cursor_enabled": False,
        "code_fusion_signals": False,
        "code_search_card_leg": False,
        "code_search_pr_leg": "off",
        "code_search_history_route": "off",
        "code_search_vector_model_default": "",
        # the model-backed stages a deployment can turn on
        "code_search_hyde_model": "hyde-model",
        "code_search_hyde_kinds": "any",
        "code_search_concept_expand_model": "concept-model",
        "code_search_concept_expand_kinds": "any",
        "code_search_rerank_default": "builtin:openai",
        "code_search_rerank_kinds": "any",
        "reads_llm_free": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    index = TinyIndex(served.embedder)
    monkeypatch.setattr(handler, "CodeRepo", lambda: index)

    async def as_of(repo: Any, org: str, ns: str) -> dict[str, Any]:
        return {"commit": "c" * 40, "stale": False}

    async def uncalibrated(org: str, ns: str) -> tuple[float, float, float]:
        # no calibration row: the scalar fallbacks
        return 0.30, 0.22, 0.62

    monkeypatch.setattr(handler, "index_as_of", as_of)
    monkeypatch.setattr(handler, "resolve_code_thresholds", uncalibrated)
    monkeypatch.setattr(embedding, "get_embedder", lambda: served.embedder)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda *a, **k: served.llm)
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", lambda *a, **k: served.llm)

    op = OPERATIONS_BY_NAME["code.search"]

    async def serve(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/code.search"
        body = json.loads(req.content)
        served.requests.append(body)
        out = await op.handler(op.input_model(**body))
        served.answers.append(out.model_dump(mode="json"))
        return httpx.Response(200, json=served.answers[-1])

    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "token")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(serve)),
    )
    return served


def _bot() -> Agent:
    return Agent("example-org", "code-uploads", "issue-pointers", auto_run=False)


async def test_an_issue_gets_the_definitions_it_is_about(deployment: Deployment) -> None:
    example = load_example()
    async with _bot() as bot:
        block = await example.pointer_block(bot, "code-uploads", ISSUE)
    lead, *entries = block.split("\n")
    assert lead == example.LEAD
    # Definitions outside test paths, in the index's order: no file header, no
    # document window and no test, though the answer holds all three.
    served = deployment.answers[0]["results"]
    assert {u["kind"] for u in served} >= {"file_header", "other"}
    assert any(u["path"].startswith("tests/") for u in served)
    assert sorted(entries) == [
        "- src/uploads/client.py:20-23 uploads.client::Client::put",
        "- src/uploads/retry.py:18-22 uploads.retry::BackoffPolicy",
        "- src/uploads/retry.py:6-15 uploads.retry::retry_upload",
    ]
    listed = [entry.split(" ")[1] for entry in entries]
    ranked = [f"{u['path']}:{u['start_line']}-{u['end_line']}" for u in served]
    assert listed == [pointer for pointer in ranked if pointer in listed]
    assert example.with_pointers("Fix the issue.", block) == f"{block}\n\nFix the issue."


async def test_the_request_is_one_search_and_embeds_once_with_no_generation_call(
    deployment: Deployment,
) -> None:
    """The claim the example and its page make. The deployment has a hypothetical-answer
    model, a concept-expansion model and an LLM reranker configured for every question:
    the request itself turns them off."""
    example = load_example()
    async with _bot() as bot:
        assert await example.pointer_block(bot, "code-uploads", ISSUE)
    assert len(deployment.requests) == 1
    sent = deployment.requests[0]
    assert {k: sent[k] for k in example.search_request("code-uploads", ISSUE)} == (
        example.search_request("code-uploads", ISSUE)
    )
    assert not sent.get("expand")
    assert deployment.llm.calls == []
    assert deployment.embedder.calls == [ISSUE]
    answer = deployment.answers[0]
    assert answer["route"] == "hybrid"
    work = answer["retrieval_work"]
    assert work["embedding_calls"] == 1
    assert not {
        "hyde_queries",
        "llm_query_expand_calls",
        "rerank_default",
        "inline_rerank_used",
    } & set(work)
    # pointers only, inside the request's budget
    assert all(u["body"] == "" for u in answer["results"])
    assert answer["tokens_returned"] <= sent["token_budget"]


@pytest.mark.parametrize(
    ("dropped", "stage"), [("llm_legs", "hyde_queries"), ("rerank", "rerank_default")]
)
async def test_without_either_field_the_same_deployment_calls_its_model(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, dropped: str, stage: str
) -> None:
    """The control: the count above is the request's doing, not the fixture's."""
    example = load_example()
    request = example.search_request

    def without(code_namespace: str, issue: str) -> dict[str, Any]:
        body = request(code_namespace, issue)
        del body[dropped]
        return body

    monkeypatch.setattr(example, "search_request", without)
    async with _bot() as bot:
        await example.pointer_block(bot, "code-uploads", ISSUE)
    assert deployment.llm.calls
    assert deployment.answers[0]["retrieval_work"][stage] == 1


async def test_an_issue_about_another_repository_gets_no_block(deployment: Deployment) -> None:
    example = load_example()
    async with _bot() as bot:
        block = await example.pointer_block(bot, "code-uploads", OTHER_REPOSITORY_ISSUE)
    answer = deployment.answers[0]
    assert answer["results"] and not answer["abstain"]
    assert answer["retrieval_risk"] == "high"
    assert block == ""
    assert example.with_pointers("Fix the issue.", block) == "Fix the issue."


def _unit(n: int, **fields: Any) -> dict[str, Any]:
    return {
        "path": f"src/pkg/module_{n}.py",
        "start_line": 10 * n,
        "end_line": 10 * n + 5,
        "symbol": f"pkg.module_{n}::handler",
        "kind": "function",
        **fields,
    }


def _reply(*units: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"results": list(units), "abstain": False, "retrieval_risk": "low", **fields}


@pytest.mark.parametrize(
    "reply",
    [
        _reply(_unit(1), abstain=True, retrieval_risk="abstain"),
        _reply(_unit(1), retrieval_risk="medium"),
        _reply(_unit(1), retrieval_risk="high"),
        _reply(),
        {},
    ],
    ids=["abstain", "medium", "high", "empty", "no-answer"],
)
def test_an_answer_the_index_does_not_stand_behind_is_refused(reply: dict[str, Any]) -> None:
    assert load_example().accept(reply) is False


def test_an_accepted_answer_with_no_definition_renders_nothing() -> None:
    example = load_example()
    reply = _reply(
        _unit(1, kind="file_header"),
        _unit(2, kind="other"),
        _unit(3, path="tests/test_module.py"),
        _unit(4, path="src/pkg/module_test.go"),
        _unit(5, path="docs/guide.md", kind="comment_block"),
    )
    assert example.accept(reply) and example.render(reply) == ""


def test_the_block_holds_eight_entries_and_about_350_tokens() -> None:
    example = load_example()
    block = example.render(_reply(*(_unit(n) for n in range(1, 21))))
    assert len(block.split("\n")) == 1 + example.MAX_ENTRIES == 9
    nested = "pkg." + "inner." * 40 + "handler"
    long = example.render(_reply(*(_unit(n, symbol=nested) for n in range(1, 21))))
    assert len(long) <= example.MAX_CHARS == 1400
    assert 1 < len(long.split("\n")) < 9


def test_an_entry_is_the_hooks_line() -> None:
    example = load_example()
    reply = _reply(
        _unit(1, signature="def handler(request, *, strict=False)"),
        _unit(1, signature="a repeated span is listed once"),
        _unit(2, start_line=7, end_line=7, symbol="", kind="symbol"),
        _unit(3, kind="class_skeleton", signature="class Handler(" + "Base, " * 20 + ")"),
    )
    assert example.render(reply, "repo/").split("\n")[1:] == [
        "- repo/src/pkg/module_1.py:10-15 pkg.module_1::handler"
        " — def handler(request, *, strict=False)",
        "- repo/src/pkg/module_2.py:7",
        "- repo/src/pkg/module_3.py:30-35 pkg.module_3::handler — "
        + ("class Handler(" + "Base, " * 20)[:80],
    ]


def test_the_block_is_worded_as_the_plugins_prompt_hook_words_it() -> None:
    """The example mirrors the hook's lead line, definition kinds, signature cut and test
    paths: a change to one of them in the hook is made in the example too."""
    example = load_example()
    hook = HOOK.read_text()
    assert f'"{example.LEAD}"' in hook
    kinds = ", ".join(f'"{kind}"' for kind in ("function", "class_skeleton", "symbol"))
    assert f"const DEFINITION_KINDS = new Set([{kinds}]);" in hook
    assert set(example.DEFINITION_KINDS) == {"function", "class_skeleton", "symbol"}
    assert f".slice(0, {example.SIGNATURE_MAX_CHARS})" in hook
    assert (
        example.TEST_PATH.pattern.replace("(?:^|/)", "(?:^|\\/)").replace("specs?)/", "specs?)\\/")
        in hook
    )


async def test_the_command_prints_the_prompt_and_help_sends_nothing(
    deployment: Deployment,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    example = load_example()
    issue = tmp_path / "issue.md"
    issue.write_text(ISSUE)
    with issue.open() as issue_file:
        await example.run(
            example.argparse.Namespace(
                org="example-org",
                code_namespace="code-uploads",
                checkout_prefix="repo/",
                issue_file=issue_file,
            )
        )
    printed = capsys.readouterr().out
    assert printed.startswith(example.LEAD + "\n- repo/src/uploads/")
    assert printed.endswith(f"\n\n{ISSUE}\n")
    monkeypatch.setattr("sys.argv", ["issue_code_pointers.py", "--help"])
    with pytest.raises(SystemExit):
        example.main()
    assert len(deployment.requests) == 1

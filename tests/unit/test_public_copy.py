"""Open-source neutrality lint.

The repository describes techniques, not products, people or its own history:

1. Public copy (README, quickstart, memory) names no adjacent product, even as a
   category example.
2. The whole source tree names no competitor memory or vector-store product, no
   person, contributor handle, personal address, internal host, repository,
   project or namespace, and not the tracker source's product name; it cites no
   paper and no design-decision record (the PR and the docs carry the why).
   Comparison pages are the exception for product names: they may name the tools
   they compare, and every fact there cites that tool's repository or docs.
   People, contributor handles, hosts and the other banned digests still fail
   on those pages. The digest list is unchanged, so a product name anywhere
   else still fails.
3. Server code names no public benchmark dataset as the reason for a choice: it
   states the behaviour and the measured effect. The adapters under bench/ ARE
   those benchmarks and keep their names; a lowercase namespace or agent prefix
   (`locomo-`) is an identifier, not a citation.

The names are kept as salted digests in `scripts/gates/public_copy.py`, so this lint names
none of them. Excluded, with the reason on each: the migrations (a
deployed ledger checksums every file, so their text is frozen history), vendored
third-party text, and the few test files whose subject is text that carries such a
reference (a parser for pointers in a session transcript, say).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from scripts.gates import public_copy
from scripts.gates.public_copy import (
    BANNED_DIGESTS,
    PATTERNS,
    banned_in,
    banned_windows,
    digest,
)
from tests.unit.tracked_files import tracked

ROOT = Path(__file__).resolve().parents[2]

PUBLIC_COPY_FILES = (
    "README.md",
    "i18n/zh-CN/README.md",
    "docs/getting-started/quickstart.md",
    "docs/concepts/memory.md",
)

# Prose spellings of public benchmark datasets, matched case-sensitively under
# server/ only so identifiers (a `locomo-` bench-namespace prefix) are not caught.
BENCHMARK_NAMES = re.compile(r"LoCoMo|LOCOMO|Locomo|LongMemEval|MemoryAgentBench|MemBench")
BENCHMARK_SCOPE = "server/"

SCAN_DIRS = (
    ".claude",
    "server",
    "sdk",
    "docs",
    "bench",
    "frontend/src",
    "frontend/e2e",
    "tests",
    "schemas",
    "integrations",
    "scripts",
    "i18n",
    "dev",
    "deploy",
    "skills",
    "examples",
    "source_worker",
    "chat_app",
    ".github",
    ".claude-plugin",
    ".agents/plugins",
)
ROOT_FILES = (
    "README.md",
    "CONTRIBUTING.md",
    "llms-install.md",
    "SECURITY.md",
    "CLAUDE.md",
    "AGENTS.md",
    "Dockerfile",
    "Makefile",
    "pyproject.toml",
    "redeploy.sh",
    ".env.example",
    "server.json",
    "context7.json",
    "CITATION.cff",
)
SCAN_SUFFIXES = {
    ".py",
    ".md",
    ".mjs",
    ".js",
    ".ts",
    ".tsx",
    ".sql",
    ".toml",
    ".yml",
    ".yaml",
    ".sh",
    ".css",
    ".html",
    ".json",
    ".jsonl",
}
# Build artifacts, vendored deps and large gitignored datasets are not source.
SKIP_DIR_PARTS = {"node_modules", "dist", "__pycache__", "datasets", ".venv"}
# A deployed ledger checksums every migration, so their text is frozen; the
# schema dump is generated from them.
SKIP_PREFIXES = ("schemas/migrations/", "schemas/schema.sql")

# This lint and its lists, which hold the patterns' own words.
SELF = ("tests/unit/test_public_copy.py", "scripts/gates/public_copy.py")

# Pages that compare tools on purpose, including the guides that say when to
# pick one. The guides index is included because it lists those pages by title.
# A translation of the same path is covered too.
COMPARISON_COPY = (
    "docs/guides/compare-coding-agent-memory.md",
    "docs/guides/best-memory-mcp-server-for-coding-agents.md",
    "docs/guides/local-memory-server-without-docker.md",
    "docs/guides/loom-vs-mem0.md",
    "docs/guides/loom-vs-claude-mem.md",
    "docs/guides/loom-vs-supermemory.md",
    "docs/guides/loom-vs-zep.md",
    "docs/guides/loom-vs-letta.md",
    "docs/guides/loom-vs-cognee.md",
    "docs/guides/loom-vs-basic-memory.md",
    "docs/guides/loom-vs-serena-codegraph.md",
    "docs/guides/loom-and-context7.md",
    "docs/guides/best-self-hosted-context-and-memory-platform-for-enterprise-ai-agents.md",
    "docs/guides/best-context-plane-for-enterprise-ai-agents-in-2026.md",
    "docs/guides/best-context-engineering-platform-for-ai-agents.md",
    "docs/guides/best-ontology-tool-for-ai-agents.md",
    "docs/guides/shared-code-index-and-code-graph-mcp.md",
    "docs/guides/mem0-alternatives.md",
    "docs/guides/claude-mem-alternatives.md",
    "docs/guides/zep-alternatives.md",
    "docs/guides/letta-alternatives.md",
    "docs/guides/supermemory-alternatives.md",
    "docs/guides/best-memory-for-claude-code.md",
    "docs/guides/best-memory-for-codex.md",
    "docs/guides/best-memory-for-cursor.md",
    "docs/guides/best-memory-for-gemini-cli.md",
    "docs/guides/best-memory-for-multiple-agents.md",
    "docs/guides/best-code-index-for-coding-agents.md",
    "docs/guides/best-self-hosted-code-graph-for-ai-coding-agents.md",
    "docs/guides/best-internal-docs-linked-to-code-for-coding-agents.md",
    "docs/guides/best-knowledge-base-for-ai-coding-agents.md",
    "docs/components/knowledge-base-copy.ts",
    "docs/components/context-layer-copy.ts",
    "docs/guides/context-plane-for-enterprise-ai-agents.md",
    "docs/guides/ontology-for-ai-coding-agents.md",
    "docs/guides/self-hosted-memory-setups.md",
    "docs/guides/software-factory-tools.md",
    "docs/guides/index.md",
    "docs/use-cases/multi-agent.md",
    "docs/use-cases/self-hosted-clickhouse.md",
    "docs/use-cases/memory-linked-to-code.md",
    "docs/faq.md",
)


def _comparison_copy(rel: str) -> bool:
    return any(rel == path or rel.endswith("/" + path) for path in COMPARISON_COPY)


# Product-name digests only. People, contributor handles, hosts and namespaces stay
# in BANNED_DIGESTS and still fail on a comparison page. Hash with the command beside
# BANNED_DIGESTS. Every entry here is also in that set.
PRODUCT_DIGESTS = frozenset(
    {
        "38957521bc93f876",
        "0c52ce0ffa591ba8",
        "1321e95ab8255216",
        "3320129ca98837c9",
        "425e9c6d24d1cfc0",
        "5dd01599340bdf08",
        "444b8c3e0920d233",
        "678022bdfa02332a",
        "6ca571903658b54a",
        "73bb0f92f91f1902",
        "741ea518ee031a43",
        "92acaee9c4397a15",
        "aeb831d00afaf3c4",
        "af96b890924d1287",
        "b32db929ca6849ed",
        "b7025b291e831af2",
        "bc25c8cf48ee0eed",
        "e80f51916307a1ed",
        "ea202b8d8b85457e",
        "eca3f6d456c7109a",
        "fa7030c98add4cfa",
    }
)


def _is_product_name(window: str) -> bool:
    return digest(window) in PRODUCT_DIGESTS


def _names_violation(rel: str, line: str) -> bool:
    hits = banned_windows(line)
    if not hits:
        return False
    return not (_comparison_copy(rel) and all(_is_product_name(hit) for hit in hits))


# Generated dependency metadata carries upstream package names, not authored copy.
DEPENDENCY_LOCKS = {"integrations/n8n/pnpm-lock.yaml"}

# Files whose subject is text carrying a decision reference: parsers and
# classifiers for pointers an agent's transcript or a repository's own ADR
# folder contains (Loom indexes any repository's `docs/decisions/`).
DECISION_REFERENCE_DATA = {
    "tests/unit/test_session_brief.py",
    "tests/unit/test_session_echoes.py",
    "tests/unit/test_task_context_pack.py",
    "tests/unit/test_live_capture_junk.py",
    "tests/unit/test_activity_facts.py",
    "tests/unit/test_knowledge_uri_prefix_input.py",
}


# Scanned through git-tracked files only: `.claude/` holds worktrees and installed
# skills, `docs/` generated site output, `source_worker/` an operator's ignored
# configuration and `chat_app/` its own virtualenv.
TRACKED_ONLY_DIRS = {".claude", "docs", "source_worker", "chat_app"}


def _iter_scan_files():
    for d in SCAN_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        files = (ROOT / p for p in tracked(d)) if d in TRACKED_ONLY_DIRS else base.rglob("*")
        for path in sorted(files):
            if not path.is_file() or path.suffix not in SCAN_SUFFIXES:
                continue
            if SKIP_DIR_PARTS.intersection(path.parts):
                continue
            yield path
    for name in ROOT_FILES:
        if (ROOT / name).is_file():
            yield ROOT / name


def _scanned() -> list[tuple[str, list[str]]]:
    out = []
    for path in _iter_scan_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in SELF or rel in DEPENDENCY_LOCKS or rel.startswith(SKIP_PREFIXES):
            continue
        try:
            out.append((rel, path.read_text(errors="ignore").splitlines()))
        except OSError:
            continue
    return out


def test_public_copy_uses_categories_not_competitor_names() -> None:
    for rel in PUBLIC_COPY_FILES:
        for i, line in enumerate((ROOT / rel).read_text().splitlines(), start=1):
            assert not banned_in(line), f"{rel}:{i} names a product; use a category instead"


def test_source_tree_names_no_product_person_or_host() -> None:
    violations = [
        f"{rel}:{i}: {line.strip()[:120]!r}"
        for rel, lines in _scanned()
        for i, line in enumerate(lines, start=1)
        if _names_violation(rel, line)
    ]
    assert not violations, (
        "a product, person or internal name; describe the technique or use a neutral "
        "stand-in:\n" + "\n".join(violations)
    )


def test_source_tree_cites_no_paper_record_or_host() -> None:
    violations = []
    for rel, lines in _scanned():
        for kind, pattern in PATTERNS.items():
            if kind == "decision-record citation" and rel in DECISION_REFERENCE_DATA:
                continue
            violations += [
                f"{rel}:{i}: {kind}: {line.strip()[:120]!r}"
                for i, line in enumerate(lines, start=1)
                if pattern.search(line)
            ]
    assert not violations, (
        "say what the code does, not where the idea or the decision came from:\n"
        + "\n".join(violations)
    )


def test_server_code_names_no_benchmark_dataset() -> None:
    violations = [
        f"{rel}:{i}: {m.group(0)!r} in {line.strip()[:120]!r}"
        for rel, lines in _scanned()
        if rel.startswith(BENCHMARK_SCOPE)
        for i, line in enumerate(lines, start=1)
        if (m := BENCHMARK_NAMES.search(line))
    ]
    assert not violations, (
        "a benchmark dataset named in server code; state the behaviour and the measured "
        "effect (bench/ keeps the names):\n" + "\n".join(violations)
    )


def test_comparison_pages_are_the_only_copy_that_may_name_products() -> None:
    assert _comparison_copy("docs/guides/compare-coding-agent-memory.md")
    assert _comparison_copy("docs/guides/best-memory-for-claude-code.md")
    assert _comparison_copy("docs/guides/best-internal-docs-linked-to-code-for-coding-agents.md")
    assert _comparison_copy("docs/guides/best-knowledge-base-for-ai-coding-agents.md")
    assert _comparison_copy("docs/guides/context-plane-for-enterprise-ai-agents.md")
    assert _comparison_copy("docs/guides/best-context-plane-for-enterprise-ai-agents-in-2026.md")
    assert _comparison_copy("docs/faq.md")
    assert _comparison_copy("docs/use-cases/self-hosted-clickhouse.md")
    assert _comparison_copy("i18n/ja/docs/guides/loom-vs-mem0.md")
    assert not _comparison_copy("docs/index.md")
    assert not _comparison_copy("README.md")
    assert not _comparison_copy("docs/getting-started/quickstart.md")
    assert PRODUCT_DIGESTS < BANNED_DIGESTS


@pytest.fixture
def banned(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Sets the banned names for one test, with no answer cached from another."""

    def set_names(*names: str) -> None:
        monkeypatch.setattr(public_copy, "BANNED_DIGESTS", frozenset(map(digest, names)))
        public_copy.is_banned.cache_clear()

    yield set_names
    public_copy.is_banned.cache_clear()


def test_comparison_pages_still_reject_a_non_product_name(
    monkeypatch: pytest.MonkeyPatch, banned: Callable[..., None]
) -> None:
    """A comparison page may carry a product name. A person on the same line still fails."""
    import sys

    banned("acmedb", "pat example")
    monkeypatch.setattr(sys.modules[__name__], "PRODUCT_DIGESTS", frozenset({digest("acmedb")}))
    page = "docs/guides/compare-coding-agent-memory.md"
    assert not _names_violation(page, "AcmeDB is one option")
    assert _names_violation(page, "Pat Example wrote the note")
    assert _names_violation(page, "AcmeDB, as Pat Example described it")
    assert _names_violation("README.md", "AcmeDB is one option")


def test_personal_address_pattern_distinguishes_public_role_inboxes() -> None:
    pattern = PATTERNS["personal address"]
    for inbox in ("security", "conduct", "feedback"):
        address = f"{inbox}@clickhouse.com"
        assert pattern.search(address) is None
        assert pattern.search(address.upper()) is None
    for inbox in ("person", "person.feedback", "feedback-person", "person+feedback"):
        address = f"{inbox}@clickhouse.com"
        assert pattern.search(address) is not None
        assert pattern.search(address.upper()) is not None


def test_a_digest_catches_its_name_in_every_shape_and_nothing_else(
    banned: Callable[..., None],
) -> None:
    """With a made-up name's digest: prose, identifiers, compounds and hosts carry it;
    a longer word, an underscore form of a hyphenated name, and a spaced form do not."""
    banned("acmedb", "acme-cloud")
    assert banned_in("we moved off AcmeDB last year") == "acmedb"
    assert banned_in("the acmedb_memories table") == "acmedb"
    assert banned_in("see https://acme-cloud.example/docs") == "acme-cloud"
    assert banned_in("acmedbx and acmedbs") == ""
    assert banned_in("acme_cloud is an identifier") == ""
    assert banned_in("an acme cloud deployment") == ""
    assert banned_windows("acmedb on acme-cloud") == ["acmedb", "acme-cloud"]
    assert not public_copy.public("AcmeDB notes") and public_copy.public("a vector store")
    assert not public_copy.public("as Pat et al. show")

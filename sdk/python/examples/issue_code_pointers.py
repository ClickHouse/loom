"""Ask Loom once, before a coding agent starts, for the code an issue is about.

Returns a short block of pointers (file, lines, definition) to put at the top of the
agent's task prompt, or nothing when the index does not stand behind its answer.
Needs an existing code index and a token with read access. Loom answers from its
index: it embeds the query once with the deployment's embedding model and makes no
text-generation call. --help sends no requests.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from typing import Any

from loom import Agent

# The lead line and the entry shape of the coding-agent plugins' prompt hook
# (integrations/claude-code-plugin/lib/prompt-pack.mjs, renderPack).
LEAD = (
    "Loom index pointers for this prompt, candidates: "
    "Read a line range to check one, search if none fits:"
)
MAX_ENTRIES = 8
MAX_CHARS = 1400  # about 350 tokens at four characters a token
SIGNATURE_MAX_CHARS = 80
# The unit kinds that name a place to edit; a file's preamble, module-level code and a
# window of a document do not.
DEFINITION_KINDS = frozenset({"function", "class_skeleton", "symbol"})
# The hook's reading of a test path: a test directory or a test-named file.
TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?)/"
    r"|(?:^|/)(?:g?test_[^/]+|[^/]+[_-]test|[^/]+\.(?:test|spec)|[^/]*Tests?)\.\w+$"
)


def search_request(code_namespace: str, issue: str) -> dict[str, Any]:
    """The one `code.search` body. The server clips a query past its own limit."""
    return {
        "namespace": code_namespace,
        "query": issue,
        "top_k": 25,  # the largest page: the block lists its first definitions
        "bodies": "none",  # pointers, no source
        "token_budget": 2500,
        "annotate": False,
        "include_lessons": False,
        # No model beyond the query embedding, whatever the deployment configures:
        "rerank": "none",
        "llm_legs": "none",
    }


def accept(reply: dict[str, Any]) -> bool:
    """The hook's gate: the index's own verdict, not the caller's optimism."""
    return (
        bool(reply.get("results"))
        and not reply.get("abstain")
        and reply.get("retrieval_risk") == "low"
    )


def render(reply: dict[str, Any], checkout_prefix: str = "") -> str:
    """The block for an accepted reply, or "" when it holds no definition."""
    lines: list[str] = []
    seen: set[str] = set()
    size = len(LEAD)
    for unit in reply.get("results") or []:
        path = str(unit.get("path") or "")
        if not path or unit.get("kind") not in DEFINITION_KINDS or TEST_PATH.search(path):
            continue
        start, end = int(unit.get("start_line") or 0), int(unit.get("end_line") or 0)
        span = f"{start}-{end}" if end > start else f"{start}"
        pointer = f"{checkout_prefix}{path}:{span}"
        if pointer in seen:
            continue
        seen.add(pointer)
        symbol = f" {unit['symbol']}" if unit.get("symbol") else ""
        signature = str(unit.get("signature") or "")[:SIGNATURE_MAX_CHARS]
        line = f"- {pointer}{symbol}" + (f" — {signature}" if signature else "")
        size += 1 + len(line)
        if size > MAX_CHARS:
            break
        lines.append(line)
        if len(lines) == MAX_ENTRIES:
            break
    return "\n".join([LEAD, *lines]) if lines else ""


async def pointer_block(
    bot: Agent, code_namespace: str, issue: str, *, checkout_prefix: str = ""
) -> str:
    """One request. "" means send the agent its task with no block."""
    reply = await bot.call("code.search", search_request(code_namespace, issue))
    return render(reply, checkout_prefix) if accept(reply) else ""


def with_pointers(task_prompt: str, block: str) -> str:
    """The task prompt with the block above it."""
    return f"{block}\n\n{task_prompt}" if block else task_prompt


async def run(args: argparse.Namespace) -> None:
    issue = args.issue_file.read()
    async with Agent(args.org, args.code_namespace, "issue-pointers") as bot:
        block = await pointer_block(
            bot, args.code_namespace, issue, checkout_prefix=args.checkout_prefix
        )
    print(with_pointers(issue, block))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", required=True)
    parser.add_argument("--code-namespace", required=True)
    parser.add_argument(
        "--checkout-prefix",
        default="",
        help="the checkout's directory under the agent's working directory, e.g. repo/",
    )
    parser.add_argument(
        "issue_file",
        nargs="?",
        type=argparse.FileType("r"),
        default=sys.stdin,
        help="the issue text (default: standard input)",
    )
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()

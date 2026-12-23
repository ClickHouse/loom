"""The headless guide's two checks of a run, and the read-only block, do what the pages say.

Each check is run as the page prints it, on the streams `claude -p --output-format
stream-json` wrote (`fixtures/headless/`), so a reader who pastes it gets what is tested.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.core.paths import REPO_ROOT
from server.memory.api.models_context import ContextPackOutput
from server.memory.api.models_for_file import MemoryForFileOutput
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import code_answers
from server.transport.lean_results import mcp_op_result

GUIDE = REPO_ROOT / "docs" / "guides" / "headless-bots.md"
INSTRUCTIONS = REPO_ROOT / "docs" / "features" / "integrations" / "agent-instructions.md"
STREAMS = Path(__file__).resolve().parent / "fixtures" / "headless"
_FENCE = re.compile(r"^(?P<ticks>`{3,})bash\n(?P<body>.*?)^(?P=ticks)$", re.DOTALL | re.MULTILINE)

needs_jq = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="the checks run under bash with jq"
)


def _shell_blocks(page: Path, holding: str) -> list[str]:
    text = page.read_text(encoding="utf-8")
    return [m["body"] for m in _FENCE.finditer(text) if holding in m["body"]]


def _run_check(says: str, stream: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Runs the guide's check that prints `says`, on a `run.jsonl` holding `stream`."""
    (check,) = _shell_blocks(GUIDE, says)
    (tmp_path / "run.jsonl").write_text(stream, encoding="utf-8")
    return subprocess.run(
        ["bash", "-c", check], cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False
    )


def _recorded(name: str) -> str:
    return (STREAMS / f"{name}.jsonl").read_text(encoding="utf-8")


@needs_jq
@pytest.mark.parametrize(
    ("stream", "passes"),
    [("connected", True), ("pending", True), ("failed", False), ("no init", False)],
)
def test_the_connection_check_fails_a_run_without_loom(
    stream: str, passes: bool, tmp_path: Path
) -> None:
    if stream == "no init":
        lines = _recorded("connected").splitlines(keepends=True)
        text = "".join(line for line in lines if '"subtype":"init"' not in line)
    else:
        text = _recorded(stream)
    done = _run_check("Loom did not connect", text, tmp_path)
    assert (done.returncode, done.stdout) == ((0, "") if passes else (1, "Loom did not connect\n"))
    assert done.stderr == ""


@needs_jq
@pytest.mark.parametrize(
    ("stream", "counts"),
    [
        ("connected", None),
        ("quiet", "3 calls, 1 failed, 2 found nothing"),
        ("pending", "0 calls, 0 failed, 0 found nothing"),
    ],
)
def test_the_answer_check_warns_of_a_run_that_got_nothing(
    stream: str, counts: str | None, tmp_path: Path
) -> None:
    done = _run_check("gave nothing", _recorded(stream), tmp_path)
    warning = f"::warning::Loom connected but gave nothing: {counts}\n" if counts else ""
    assert (done.returncode, done.stdout, done.stderr) == (0, warning, "")


def _sent(op: str, output: Any) -> dict[str, Any]:
    """`output` in the form an MCP client reads it."""
    sent: dict[str, Any] = mcp_op_result(op, output.model_dump(mode="json"), {}, None)
    return sent


def _pack(rendered: str, **meta: Any) -> dict[str, Any]:
    sections = {"memories": rendered} if rendered else {}
    pack = ContextPackOutput(
        rendered=rendered,
        sections=sections,
        section_count=len(sections),
        section_meta={"memories": meta} if meta else {},
        token_budget=100,
    )
    return _sent("context.pack", pack)


_ABSTAINS = {"results": [], "abstain": True}
_HIT = {"source_uri": "docs/retries.md"}


@needs_jq
@pytest.mark.parametrize(
    ("answer", "found_nothing"),
    [
        pytest.param(_pack(""), True, id="an empty pack"),
        pytest.param(_pack("weak rows", abstain=True), True, id="an abstaining pack"),
        pytest.param(_pack("a rule"), False, id="a pack"),
        pytest.param(
            _sent("memory.for_file", MemoryForFileOutput(path="a.py", total=0, hits=[])),
            True,
            id="a file no memory names",
        ),
        pytest.param({"abstain": True, "results": [_HIT]}, True, id="an abstaining code search"),
        pytest.param(
            code_answers.not_indexed("code-api")["structuredContent"],
            True,
            id="a repository that is not indexed",
        ),
        pytest.param(
            {"memory": _ABSTAINS, "knowledge": {"results": []}}, True, id="a search of nothing"
        ),
        pytest.param(
            {"memory": _ABSTAINS, "knowledge": {"results": [_HIT]}},
            False,
            id="a search whose documents answer",
        ),
        pytest.param("Output too large. Saved to a file.", False, id="an answer that is no JSON"),
    ],
)
def test_the_answer_check_tells_an_empty_answer(
    answer: dict[str, Any] | str, found_nothing: bool, tmp_path: Path
) -> None:
    text = answer if isinstance(answer, str) else json.dumps(answer)
    call = {"type": "tool_use", "id": "t1", "name": "mcp__loom__loom_op", "input": {}}
    for content in (text, [{"type": "text", "text": text}]):
        result = {"type": "tool_result", "tool_use_id": "t1", "content": content}
        stream = "\n".join(
            json.dumps({"type": kind, "message": {"content": [block]}})
            for kind, block in (("assistant", call), ("user", result))
        )
        done = _run_check("gave nothing", stream, tmp_path)
        assert (bool(done.stdout), done.stderr) == (found_nothing, ""), content


def test_the_read_only_block_is_found_by_its_own_command(tmp_path: Path) -> None:
    commands = [
        *_shell_blocks(INSTRUCTIONS, "awk '/^## Loom"),
        *_shell_blocks(GUIDE, "awk '/^## Loom"),
    ]
    page = tmp_path / INSTRUCTIONS.relative_to(REPO_ROOT)
    page.parent.mkdir(parents=True)
    shutil.copy(INSTRUCTIONS, page)
    blocks = []
    for command in commands:
        subprocess.run(["bash", "-c", command], cwd=tmp_path, timeout=30, check=True)
        blocks.append((tmp_path / "loom-instructions.md").read_text(encoding="utf-8"))
    read_only, full = "## Loom: read-only memory and code index", "## Loom: memory and code index"
    assert [b.splitlines()[0] for b in blocks] == [read_only, full, read_only]
    assert blocks[0] == blocks[2]
    assert all(b.count("\n## ") == 0 and "```" not in b for b in blocks)

    # Each op the block names is one a `context` connection runs.
    named = set(re.findall(r"`((?:code|context|memory)\.[a-z_]+)`", blocks[0]))
    assert {"context.pack", "memory.for_file", "code.symbol"} <= named
    assert [op for op in sorted(named) if not OPERATIONS_BY_NAME[op].read_only] == []

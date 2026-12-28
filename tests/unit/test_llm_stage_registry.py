"""Every LLM stage literal in the server is a registered stage.

`genai.llm_stage` maps an unknown name to "other" so the metric label set
stays bounded — which also means an unregistered helper disappears from
cost and latency attribution. This test makes the registry the source of
truth: a new `llm_stage("x")`, `@staged("x")`, `stage="x"` or
`kwargs["stage"] = "x"` literal must be added to `_KNOWN_STAGES` to ship.
A drop stage (`record_memory_drop(stage=...)`) is no LLM stage: it goes
in a `DROP_STAGE` constant, which the scan does not read.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from server.observability import genai

ROOT = Path(__file__).resolve().parents[2] / "server"
_PATTERNS = (
    re.compile(r'llm_stage\(\s*"([A-Za-z0-9_.]+)"\s*\)'),
    re.compile(r'@staged\(\s*"([A-Za-z0-9_.]+)"\s*\)'),
    re.compile(r'\bstage\s*(?::\s*str\s*)?=\s*"([A-Za-z0-9_.]+)"'),
    re.compile(r'"stage"\s*\]\s*=\s*"([A-Za-z0-9_.]+)"'),
)


# Only these sites use `stage` for a record, a candidate order or a memory's stage, or
# for the step of a code grep that reads source, which names its span, budget cut and
# degradation: a call's keyword, or an assignment to an object's attribute (`hit.stage`)
# or to a mapping's key (`rec["stage"]`).
_NOT_LLM = {
    ("last_touched", "server/code/app/why.py"): "CodeBlameRangeInput",
    ("decided", "server/tasks/app/questions.py"): "DecisionRecordInput",
    ("proposed", "server/memory/app/decision_extract.py"): "DecisionRecordInput",
    ("undecided", "server/memory/app/search/guidance.py"): "hit.stage",
    ("decided", "server/memory/app/decision.py"): 'rec["stage"]',
    ("undecided", "server/cli/shell.py"): 'hit["stage"]',
    ("context_recovery", "server/code/app/grep_source.py"): "_read_verified",
    ("split_line_check", "server/code/app/grep_source.py"): "_read_verified",
}


def _written_at(target: ast.expr, site: str) -> tuple[int, int] | None:
    """Where a pattern's match of an assignment to `target` starts, when `target` is the
    attribute or the key `site`: at the attribute's name, or at the key's literal."""
    if not isinstance(target, ast.Attribute | ast.Subscript):
        return None
    if not isinstance(target.value, ast.Name):
        return None
    owner = target.value.id
    if isinstance(target, ast.Attribute):
        if f"{owner}.{target.attr}" != site:
            return None
        return target.end_lineno, target.end_col_offset - len("stage")
    key = target.slice
    if isinstance(key, ast.Constant) and f'{owner}["{key.value}"]' == site:
        return key.lineno, key.col_offset
    return None


def _site_stages(node: ast.AST, name: str, site: str) -> set[tuple[int, int, str]]:
    """Where `node` writes the literal `name` at `site`: the `stage` keyword of a call of
    `site`, or the target of `site = "name"` when `site` is an attribute or a key."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == site:
        return {(kw.lineno, kw.col_offset, name) for kw in node.keywords if kw.arg == "stage"}
    if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)):
        return set()
    return {(*at, name) for target in node.targets if (at := _written_at(target, site)) is not None}


def _exempt_sites(text: str, rel: str) -> set[tuple[int, int, str]]:
    """Positions of exempt sites, so a model call in the same file still counts."""
    exempt = {name: site for (name, file), site in _NOT_LLM.items() if file == rel}
    if not exempt:
        return set()
    return {
        found
        for node in ast.walk(ast.parse(text))
        for name, site in exempt.items()
        for found in _site_stages(node, name, site)
    }


def stage_literals(root: Path = ROOT) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = str(path.relative_to(root.parent))
        ignored = _exempt_sites(text, rel)
        for pat in _PATTERNS:
            for m in pat.finditer(text):
                if ignored:
                    line = text.count("\n", 0, m.start()) + 1
                    start = text.rfind("\n", 0, m.start()) + 1
                    if (line, len(text[start : m.start()].encode()), m.group(1)) in ignored:
                        continue
                found.setdefault(m.group(1), []).append(rel)
    return found


def test_a_decision_stage_does_not_hide_a_model_stage(tmp_path: Path) -> None:
    target = tmp_path / "server/memory/app/decision_extract.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        'DecisionRecordInput(stage="proposed" if is_pr else value)\n'
        '_call(stage="proposed")\n'
        'with llm_stage("proposed"):\n    pass\n'
    )
    assert stage_literals(tmp_path / "server") == {
        "proposed": ["server/memory/app/decision_extract.py"] * 2
    }


def test_a_memory_stage_does_not_hide_a_model_stage(tmp_path: Path) -> None:
    target = tmp_path / "server/memory/app/search/guidance.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        'hit.stage = "undecided"\n'
        'row.stage = "undecided"\n'
        '_call(stage="undecided")\n'
        'with llm_stage("undecided"):\n    pass\n'
    )
    assert stage_literals(tmp_path / "server") == {
        "undecided": ["server/memory/app/search/guidance.py"] * 3
    }


def test_a_stage_set_by_key_is_read_and_a_record_stage_does_not_hide_it(tmp_path: Path) -> None:
    target = tmp_path / "server/memory/app/decision.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        'rec["stage"] = "decided"\n'
        'row["stage"] = "decided"\n'
        'kwargs["stage"] = "ask_decompose"\n'
        "_call(**kwargs)\n"
    )
    assert stage_literals(tmp_path / "server") == {
        "decided": ["server/memory/app/decision.py"],
        "ask_decompose": ["server/memory/app/decision.py"],
    }


def test_each_listed_non_llm_literal_is_still_in_its_file() -> None:
    for (literal, rel), site in _NOT_LLM.items():
        written = f'stage="{literal}"' if site.isidentifier() else f'{site} = "{literal}"'
        assert written in (ROOT.parent / rel).read_text(), (literal, rel)


def test_every_stage_literal_is_registered() -> None:
    found = stage_literals()
    assert found, "no stage literals found — the scan is broken"
    unknown = {name: files for name, files in found.items() if name not in genai._KNOWN_STAGES}
    assert not unknown, (
        f"stage literals not in genai._KNOWN_STAGES: {unknown}; a drop stage "
        "(`record_memory_drop`) goes in a DROP_STAGE constant instead"
    )


# Stage names built at runtime rather than written as a literal.
_BUILT = {"ask_synthesize_cheap", "ask_synthesize_mid"}  # f"ask_synthesize_{tier}" (cascade.py)
_CONSTANTS = {"bulk_contextualize"}  # chunk_context.STAGE


def test_every_registered_stage_has_a_caller() -> None:
    """A stage whose caller was retired is a dead label; drop it with the caller."""
    found = set(stage_literals())
    dead = set(genai._KNOWN_STAGES) - found - _BUILT - _CONSTANTS - {"other"}
    assert not dead, f"registered stages no server code sets: {sorted(dead)}"


def test_unknown_stage_still_collapses_to_other() -> None:
    with genai.llm_stage("not_a_registered_stage"):
        assert genai.current_stage() == "other"
    with genai.llm_stage("ask_decompose"):
        assert genai.current_stage() == "ask_decompose"


def test_query_only_classification_covers_the_decomposition_leg() -> None:
    assert "ask_decompose" in genai._QUERY_ONLY_STAGES
    # Legs that paste stored memories into the prompt stay content-class.
    for name in ("ask_deep_select", "ask_consistency", "ask_premise"):
        assert name not in genai._QUERY_ONLY_STAGES

"""Write the parity fixture for the browser port of the instruction-file check.

The inputs are the pure-function cases in tests/unit/test_instructions_lint.py, plus one
row per instruction-file pattern. The expected values are whatever
server.code.app.index.instructions_lint returns, so a change there fails `--check`
until the fixture and the browser port are updated together.

    python scripts/docs_site/instructions_lint_fixture.py
    python scripts/docs_site/instructions_lint_fixture.py --check
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.code.app.index import instructions_lint as lint  # noqa: E402

OUT = ROOT / "docs" / "lib" / "instructions-lint-fixture.json"

# tests/unit/test_instructions_lint.py: test_instruction_files_are_the_ones_agents_read
TREE = [
    "CLAUDE.md",
    ".claude/CLAUDE.md",
    ".claude/skills/review/SKILL.md",
    ".github/copilot-instructions.md",
    "src/Interpreters/executeQuery.cpp",
    "src/Core/Settings.cpp",
    "ci/jobs/scripts/private_sync_pr.py",
    "tests/ci/release.py",
    "README.md",
]

# The same patterns, one path that matches and one that must not, so a browser regex
# that compiles but matches a different string still fails.
PATTERN_PATHS = [
    "CLAUDE.md",
    "AGENTS.md",
    "AGENTS.override.md",
    "GEMINI.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
    ".github/instructions/style.md",
    ".github/instructions/nested/style.md",
    ".github/agents/review.md",
    ".github/skills/review.md",
    ".github/prompts/review.md",
    ".claude/skills/review/SKILL.md",
    ".cursor/rules/style.md",
    ".cursor/rules/style.mdc",
    ".agent/guide.md",
    ".agents/guide.md",
    ".agents/nested/guide.md",
    "skills/review/SKILL.md",
    "README.md",
    "src/Interpreters/executeQuery.cpp",
    "skills/nested/review/SKILL.md",
    ".claude/notes.txt",
    "docs/guide.md",
]

# test_extract_refs_finds_paths_and_skips_placeholders_and_urls
EXTRACT_TEXT = "\n".join(
    [
        "Read src/Core/Settings.cpp and `./src/Interpreters/executeQuery.cpp`.",
        "See https://github.com/x/y/blob/main/docs/guide.md for more.",
        "Edit src/path/File.cpp or path/to/thing.py — illustrative.",
        "Version 26.1.2 is current.",
        "```bash",
        "python ci/jobs/private_sync_pr.py --check",
        "```",
        "`DB::IColumn::insert()` and `DB::Settings` are symbols.",
    ]
)

# test_lint_text_reports_missing_paths_with_move_suggestions
MISSING_TEXT = (
    "Run ci/jobs/private_sync_pr.py then tests/ci/auto_release.py; see src/Core/Settings.cpp."
)

# test_lint_text_judges_only_resolved_symbols
SYMBOL_TEXT = "Call `DB::IColumn::insert` not `DB::Gone::away`; `Other::thing` unknown."

# test_skill_relative_paths_resolve_and_runtime_artefacts_are_ignored
SKILL_TREE = [
    ".claude/skills/perf/SKILL.md",
    ".claude/skills/perf/scripts/perf_api.py",
    ".claude/skills/perf/references/ci-api.md",
    "src/Core/Settings.cpp",
    "cmake/CMakeLists.txt",
]
SKILL_TEXT = "\n".join(
    [
        "Run scripts/perf_api.py, read references/ci-api.md, then scripts/gone.py.",
        "Output lands in tmp/perf-output.tsv and left/server.log.",
        "```",
        "cmake -DFOO=ON -Dcmake/CMakeLists.txt src/Core/Settings.cpp",
        "```",
    ]
)

# test_suggest_paths_prefers_shared_directory_prefix
SUGGEST_TREE = ["a/b/x.py", "z/x.py", "a/x.py", "q/r/s/x.py"]

# A match after a mismatch still counts. The first directory changed and the
# rest did not, so those three outrank a strict prefix of the missing path.
RANK_TREE = ["m/b/c/x.py", "n/b/c/x.py", "o/b/c/x.py", "a/b/x.py", "a/x.py", "z/x.py"]

# Python's \w includes these letters, so the path is glued to the word and dropped.
UNICODE_TEXTS = [
    "见src/Missing.cpp",
    "参照するsrc/Missing.cppです",
]


def _ref(ref: lint.Ref) -> dict[str, object]:
    return {
        "kind": ref.kind,
        "value": ref.value,
        "line": ref.line,
        "in_code_block": ref.in_code_block,
    }


def _stale(finding: lint.Finding) -> dict[str, object]:
    return {**_ref(finding.ref), "suggestions": list(finding.suggestions)}


def _lint(path: str, text: str, tree: list[str], symbols: dict[str, bool] | None = None) -> dict:
    report = lint.lint_text(path, text, set(tree), symbol_exists=symbols)
    return {"refs": report.refs, "stale": [_stale(item) for item in report.stale]}


def fixture() -> dict[str, object]:
    """The patterns and the case results, both taken from the Python check."""
    cases: list[dict[str, object]] = [
        {
            "op": "is_instruction_file",
            "path": path,
            "expect": lint.is_instruction_file(path),
        }
        for path in PATTERN_PATHS
    ]
    cases.append(
        {
            "op": "find_instruction_files",
            "tree": TREE,
            "expect": lint.find_instruction_files(TREE),
        }
    )
    cases.append(
        {
            "op": "extract_refs",
            "text": EXTRACT_TEXT,
            "symbols": True,
            "expect": [_ref(ref) for ref in lint.extract_refs(EXTRACT_TEXT, symbols=True)],
        }
    )
    cases.append(
        {
            "op": "extract_refs",
            "text": EXTRACT_TEXT,
            "symbols": False,
            "expect": [_ref(ref) for ref in lint.extract_refs(EXTRACT_TEXT, symbols=False)],
        }
    )
    cases.append(
        {
            "op": "lint_text",
            "path": "CLAUDE.md",
            "text": MISSING_TEXT,
            "tree": TREE,
            "expect": _lint("CLAUDE.md", MISSING_TEXT, TREE),
        }
    )
    cases.append(
        {
            "op": "lint_text",
            "path": "AGENTS.md",
            "text": SYMBOL_TEXT,
            "tree": TREE,
            "symbol_exists": {"DB::IColumn::insert": True, "DB::Gone::away": False},
            "expect": _lint(
                "AGENTS.md",
                SYMBOL_TEXT,
                TREE,
                {"DB::IColumn::insert": True, "DB::Gone::away": False},
            ),
        }
    )
    cases.append(
        {
            "op": "lint_text",
            "path": ".claude/skills/perf/SKILL.md",
            "text": SKILL_TEXT,
            "tree": SKILL_TREE,
            "expect": _lint(".claude/skills/perf/SKILL.md", SKILL_TEXT, SKILL_TREE),
        }
    )
    cases.append(
        {
            "op": "suggest_paths",
            "missing": "a/b/c/x.py",
            "tree": SUGGEST_TREE,
            "limit": 2,
            "expect": lint.suggest_paths("a/b/c/x.py", set(SUGGEST_TREE), limit=2),
        }
    )
    for limit in (3, 1):
        cases.append(
            {
                "op": "suggest_paths",
                "missing": "a/b/c/x.py",
                "tree": RANK_TREE,
                "limit": limit,
                "expect": lint.suggest_paths("a/b/c/x.py", set(RANK_TREE), limit=limit),
            }
        )
    for text in UNICODE_TEXTS:
        cases.append(
            {
                "op": "extract_refs",
                "text": text,
                "symbols": False,
                "expect": [_ref(ref) for ref in lint.extract_refs(text, symbols=False)],
            }
        )
    return {
        "source": "server/code/app/index/instructions_lint.py",
        "instruction_file_patterns": list(lint.INSTRUCTION_FILE_PATTERNS),
        "path_re": lint._PATH_RE.pattern,
        "symbol_re": lint._SYMBOL_RE.pattern,
        "placeholder_parts": sorted(lint._PLACEHOLDER_PARTS),
        "placeholder_chars": lint._PLACEHOLDER_CHARS.pattern,
        "versionish": lint._VERSIONISH.pattern,
        "cases": cases,
    }


def render() -> str:
    return json.dumps(fixture(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        have = OUT.read_text(encoding="utf-8") if OUT.is_file() else ""
        if have != text:
            print(
                f"{OUT.relative_to(ROOT)} is stale; regenerate it with this script", file=sys.stderr
            )
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(OUT.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

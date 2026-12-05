"""The package rules, run over every skill folder this repository tracks.

The repository's own skills are the nearest real packages. Each folder with a
`SKILL.md` is checked as a package of its tracked files, and the refusal codes are
compared with the table below. The test fails when a folder is not listed, when a
listed refusal is missing, or when another appears: a rule that starts refusing
ordinary skills, or stops refusing a script, shows here first.
"""

from __future__ import annotations

from server.identity.domain import skill_format as sf
from tests.unit.tracked_files import ROOT, tracked

# `metadata: {internal: true}` holds a boolean, and the format's `metadata` is a map of
# string to string: the development skills carry it for the installer that reads it.
_UNQUOTED_METADATA = {"frontmatter_value"}
_PLUGIN_SKILLS = (
    "improve-loom-for-my-repo",
    "loom-code",
    "loom-memory",
    "loom-mentor",
    "loom-optimize",
    "loom-session",
    "loom-setup",
)

EXPECTED: dict[str, set[str]] = {
    **{
        f".claude/skills/{name}": set(_UNQUOTED_METADATA)
        for name in (
            "loom-address-review",
            "loom-bench",
            "loom-change",
            "loom-debug",
            "loom-dev-setup",
            "loom-file-issue",
            "loom-investigate-ci",
            "loom-pre-push",
            "loom-release",
            "loom-review",
            "loom-ship-pr",
        )
    },
    # `agents/openai.yaml`: a host's configuration beside the skill.
    ".claude/skills/loom-deploy": {"path_host_dir", *_UNQUOTED_METADATA},
    # `scripts/check_prose.py`: a script.
    ".claude/skills/loom-writing": {"file_type", *_UNQUOTED_METADATA},
    **{f"integrations/claude-code-plugin/skills/{name}": set() for name in _PLUGIN_SKILLS},
    **{f"integrations/codex-plugin/skills/{name}": set() for name in _PLUGIN_SKILLS},
    # `scripts/ensure-node.sh`: a script.
    "integrations/claude-code-plugin/skills/loom-status": {"file_type"},
    "integrations/codex-plugin/skills/loom-status": {"file_type"},
    "server/transport/served_skills/loom-code": set(),
    "server/transport/served_skills/loom-memory": set(),
    "skills/loom": set(),
    "skills/loom-code": set(),
    "skills/loom-memory": set(),
    "skills/loom-status": set(),
}


def _packages() -> dict[str, list[tuple[str, str]]]:
    files = tracked()
    folders = sorted(p.removesuffix("/SKILL.md") for p in files if p.endswith("/SKILL.md"))
    return {
        folder: [
            (p.removeprefix(folder + "/"), (ROOT / p).read_text(encoding="utf-8"))
            for p in files
            if p.startswith(folder + "/")
        ]
        for folder in folders
    }


def test_every_repository_skill_folder_gets_the_refusals_its_row_names() -> None:
    packages = _packages()
    got = {
        folder: {r.code for r in sf.check_package(files).refusals}
        for folder, files in packages.items()
    }
    assert got.keys() == EXPECTED.keys(), sorted(got.keys() ^ EXPECTED.keys())
    wrong = {f: (sorted(got[f]), sorted(EXPECTED[f])) for f in got if got[f] != EXPECTED[f]}
    assert not wrong, f"folder: (refused, expected) {wrong}"


def test_an_accepted_folder_answers_its_name_and_a_hash() -> None:
    for folder, files in _packages().items():
        report = sf.check_package(files)
        assert report.ok == (not EXPECTED[folder]), folder
        assert report.name == folder.rsplit("/", 1)[-1], folder
        path_refused = EXPECTED[folder] & set(sf.PATH_CODES)
        assert len(report.content_sha256) == (0 if path_refused else 64), folder
        assert report.file_count == len(files) and report.bytes > 0
